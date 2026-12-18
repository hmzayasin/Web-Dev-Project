from pathlib import Path
from functools import wraps
from uuid import uuid4
from flask import Blueprint,render_template,request,redirect,url_for,flash,current_app,send_from_directory,abort,jsonify
from flask_login import login_required,current_user
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app import db
from app.application_rules import (
    MAX_STATUS_NOTE_LENGTH, STATUS_TRANSITIONS, WITHDRAWABLE_STATUSES,
    is_withdrawable, validate_status_change,
)
from app.apply_window import check_apply_window
from app.csrf import csrf_protect
from app.cv_files import copy_profile_cv, cv_exists, remove_cv, save_application_cv, store_cv, validate_cv_upload
from app.models import Vacancy,User,Application,Employer,StatusEvent
from app.vacancy_rules import clean_page
main_bp=Blueprint("main",__name__)
def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        @login_required
        def wrapped(*a,**kw):
            if current_user.role not in roles: abort(403)
            return fn(*a,**kw)
        return wrapped
    return deco
@main_bp.route("/")
def home():
    vacancies=Vacancy.public_query().order_by(Vacancy.created_at.desc(), Vacancy.id.desc()).limit(6).all()
    return render_template("home.html",vacancies=vacancies)
@main_bp.route("/jobs")
def jobs():
    # F5: server-side search + filters (the page also filters live in the browser, see static/js/jobs.js)
    q=request.args.get("q","").strip()[:100]; location=request.args.get("location","").strip()
    job_type=request.args.get("type","").strip(); sort=request.args.get("sort","newest")
    if sort not in ("newest","closing"): sort="newest"
    page=clean_page(request.args.get("page"))
    # drop-down options straight from the database (SELECT DISTINCT), not by loading every vacancy
    locations=[l for (l,) in Vacancy.public_query().with_entities(Vacancy.location).distinct().order_by(Vacancy.location) if l]
    job_types=[t for (t,) in Vacancy.public_query().with_entities(Vacancy.job_type).distinct().order_by(Vacancy.job_type) if t]
    query=Vacancy.public_query()
    if q:
        like=f"%{q}%"; query=query.filter(db.or_(Vacancy.title.ilike(like),Vacancy.location.ilike(like),Vacancy.description.ilike(like),Employer.name.ilike(like)))
    if location: query=query.filter(Vacancy.location==location)
    if job_type: query=query.filter(Vacancy.job_type==job_type)
    if sort=="closing": query=query.order_by(Vacancy.closing_date.is_(None),Vacancy.closing_date.asc(),Vacancy.created_at.desc())
    else: query=query.order_by(Vacancy.created_at.desc())
    pagination=query.paginate(page=page,per_page=current_app.config.get("JOBS_PER_PAGE",9),error_out=False)
    return render_template("jobs.html",vacancies=pagination.items,pagination=pagination,q=q,location=location,
                           job_type=job_type,sort=sort,locations=locations,job_types=job_types)
@main_bp.route("/jobs/<int:vid>")
def vacancy_detail(vid):
    # F6: public may see open AND closed vacancies of verified employers (closed ones show a closing banner);
    # drafts / hidden / removed / unverified-employer vacancies are 404 except to that employer's staff and admins (R1, R6).
    v=db.get_or_404(Vacancy,vid)
    if v.status=="removed": abort(404)
    staff=current_user.is_authenticated and (current_user.role=="admin" or (current_user.role in ("recruiter","reviewer") and current_user.employer_id==v.employer_id))
    public=v.status in ("open","closed") and v.employer.status=="verified"
    if not public and not staff: abort(404)
    application=None
    if current_user.is_authenticated and current_user.role=="applicant":
        application=Application.query.filter_by(vacancy_id=v.id,applicant_id=current_user.id).first()
    return render_template("vacancy_detail.html",vacancy=v,state=v.effective_status,staff=staff,application=application)
@main_bp.route("/dashboard")
@login_required
def dashboard():
    vacancies=[]
    applications=[]
    has_accepted_offer = False
    if current_user.role=="recruiter" and current_user.employer_id:
        vacancies=Vacancy.query.filter_by(employer_id=current_user.employer_id).filter(Vacancy.status!="removed").all()
    elif current_user.role=="admin": vacancies=Vacancy.query.filter(Vacancy.status!="removed").all()
    elif current_user.role=="applicant":
        applications=(Application.query.filter_by(applicant_id=current_user.id)
                      .order_by(Application.created_at.desc()).all())
        has_accepted_offer = any(application.status == "Accepted" for application in applications)
    timelines = {application.id: [] for application in applications}
    if timelines:
        events = (StatusEvent.query.filter(StatusEvent.application_id.in_(timelines))
                  .order_by(StatusEvent.created_at.asc(), StatusEvent.id.asc()).all())
        for event in events:
            timelines[event.application_id].append(event)
    return render_template("dashboard.html",vacancies=vacancies,applications=applications,
                           status_transitions=STATUS_TRANSITIONS, timelines=timelines,
                           has_accepted_offer=has_accepted_offer,
                           demo_mode=current_app.config.get("DEMO_MODE", False))


@main_bp.route("/jobs/<int:vid>/apply", methods=["POST"])
@role_required("applicant")
def apply(vid):
    csrf_protect()
    vacancy = db.get_or_404(Vacancy, vid)
    # R2 with a grace period for requests delayed in transit (see app/apply_window.py)
    accepted, arrived_late = check_apply_window(vacancy, current_user.id, request.form.get("apply_token"))
    if not accepted:
        flash("This vacancy is not accepting applications. The closing date has passed or it was closed.", "error")
        return redirect(url_for("main.vacancy_detail", vid=vid))

    existing = Application.query.filter_by(vacancy_id=vid, applicant_id=current_user.id).first()
    if existing and existing.status != "Withdrawn":
        flash("You have already applied for this vacancy.", "error")
        return redirect(url_for("main.vacancy_detail", vid=vid))

    # Which CV goes with this application: the profile CV, or a different one uploaded just for this job.
    upload = request.files.get("cv")
    has_upload = bool(upload and upload.filename)
    choice = request.form.get("cv_choice") or ("upload" if has_upload else "profile")
    if choice == "upload":
        if not has_upload:
            flash("Choose a CV file to upload, or send your profile CV instead.", "error")
            return redirect(url_for("main.vacancy_detail", vid=vid))
        try:
            stored_cv, cv_error = save_application_cv(upload, current_user.id)
        except OSError:
            current_app.logger.exception("Unable to save application CV for user %s", current_user.id)
            flash("The CV could not be saved. Please try again.", "error")
            return redirect(url_for("main.vacancy_detail", vid=vid))
        if stored_cv is None:
            flash(cv_error or "Upload a PDF, DOC or DOCX file.", "error")
            return redirect(url_for("main.vacancy_detail", vid=vid))
    else:
        if not cv_exists(current_user.cv_filename):
            flash("Upload a CV to your profile, or attach one to this application.", "error")
            return redirect(url_for("main.profile"))
        stored_cv = copy_profile_cv(current_user.cv_filename, current_user.id)

    if existing:
        application = existing
        previous_status = application.status
        application.status = "Submitted"
        application.cv_filename = stored_cv
        application.cv_removed_at = None
        db.session.flush()
        note = ("Application reopened and submitted. It was started before the deadline and arrived during the grace period."
                if arrived_late else "Application reopened and submitted.")
        db.session.add(StatusEvent(
            application_id=application.id, from_status=previous_status, to_status="Submitted",
            note=note, created_by_id=current_user.id,
        ))
    else:
        application = Application(vacancy_id=vid, applicant_id=current_user.id, cv_filename=stored_cv)
        db.session.add(application)
        db.session.flush()
        note = ("Application submitted. It was started before the deadline and arrived during the grace period."
                if arrived_late else "Application submitted.")
        db.session.add(StatusEvent(
            application_id=application.id, from_status=None, to_status="Submitted",
            note=note, created_by_id=current_user.id,
        ))
    try:
        db.session.commit()
    except IntegrityError:          # R3: a resent request raced the first one
        db.session.rollback()
        remove_cv(stored_cv)
        flash("You have already applied for this vacancy.", "error")
        return redirect(url_for("main.vacancy_detail", vid=vid))

    if arrived_late:
        flash("Your application arrived just after the deadline, but you started it in time, so it has been accepted.", "success")
    else:
        flash("Your application has been submitted.", "success")
    return redirect(url_for("main.dashboard"))


@main_bp.route("/applications/<int:aid>/status", methods=["POST"])
@role_required("recruiter")
def update_application_status(aid):
    csrf_protect()
    # #5 (S): Unverified employers must not process applications.
    if current_user.employer is None or current_user.employer.status != "verified":
        abort(403)
    if not request.is_json:
        return jsonify(error="Send this update as a JSON request."), 415
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Invalid JSON request."), 400

    application = db.get_or_404(Application, aid)
    if not current_user.employer_id or application.vacancy.employer_id != current_user.employer_id:
        abort(403)

    observed_status = (
        payload.get("expected_status")
        or payload.get("observed_status")
        or payload.get("version")
    )
    if observed_status is not None and observed_status != application.status:
        return jsonify(
            error="This application changed since you opened it. Reload the page and try again.",
            current_status=application.status,
        ), 409

    next_status = payload.get("status")
    note = payload.get("note", "")
    error = validate_status_change(application.status, next_status, note)
    if error:
        return jsonify(error=error), 400

    previous_status = application.status
    application.status = next_status
    db.session.add(StatusEvent(
        application_id=application.id, from_status=previous_status,
        to_status=next_status, note=note.strip(), created_by_id=current_user.id,
    ))
    db.session.commit()
    return jsonify(application_id=application.id, status=application.status,
                   note=note.strip()), 200


@main_bp.route("/applications/<int:aid>/withdraw", methods=["POST"])
@role_required("applicant")
def withdraw_application(aid):
    csrf_protect()
    application = db.get_or_404(Application, aid)
    if application.applicant_id != current_user.id:
        abort(403)
    if not is_withdrawable(application.status):
        flash("This application can no longer be withdrawn.", "error")
        return redirect(url_for("main.dashboard"))

    note = (request.form.get("note") or "").strip()
    if len(note) > MAX_STATUS_NOTE_LENGTH:
        flash(f"The withdrawal note must be at most {MAX_STATUS_NOTE_LENGTH} characters.", "error")
        return redirect(url_for("main.dashboard"))

    previous_status = application.status
    application.status = "Withdrawn"
    db.session.add(StatusEvent(
        application_id=application.id, from_status=previous_status,
        to_status="Withdrawn", note=note or "Application withdrawn by applicant.",
        created_by_id=current_user.id,
    ))
    db.session.commit()
    flash("Your application has been withdrawn.", "success")
    return redirect(url_for("main.dashboard"))


def _change_status_if(application_id, expected, new_status):
    """Change a status only if it is STILL `expected` (one atomic UPDATE). True if this request did it.

    Reading a status and writing a new one later leaves a gap another request can land in
    (a second tab, a double click, a moderator removing the vacancy). Putting the expected status
    in the WHERE clause closes the gap: the database lets exactly one request win.
    """
    result = db.session.execute(
        update(Application)
        .where(Application.id == application_id, Application.status == expected)
        .values(status=new_status)
    )
    return result.rowcount == 1


@main_bp.route("/applications/<int:aid>/accept-offer", methods=["POST"])
@role_required("applicant")
def accept_offer(aid):
    csrf_protect()
    application = db.get_or_404(Application, aid)
    if application.applicant_id != current_user.id:
        abort(403)

    accepted = Application.query.filter_by(
        applicant_id=current_user.id, status="Accepted"
    ).first()
    if accepted:
        flash("You have already accepted an offer. Only one offer can be accepted.", "error")
        return redirect(url_for("main.dashboard"))
    if application.status != "Offer":
        flash("Only an offer can be accepted.", "error")
        return redirect(url_for("main.dashboard"))

    # Claim the offer atomically. This fails (changes nothing) if the offer was withdrawn, removed
    # or accepted by a racing request since we read it, and the database's unique index refuses a
    # second accepted offer for the same applicant even if two requests get this far together.
    try:
        claimed = _change_status_if(application.id, "Offer", "Accepted")
    except IntegrityError:
        db.session.rollback()
        flash("You have already accepted an offer. Only one offer can be accepted.", "error")
        return redirect(url_for("main.dashboard"))
    if not claimed:
        db.session.rollback()
        flash("This offer is no longer available to accept. Reload your dashboard to see its status.", "error")
        return redirect(url_for("main.dashboard"))

    db.session.add(StatusEvent(
        application_id=application.id,
        from_status="Offer",
        to_status="Accepted",
        note="Offer accepted by applicant.",
        created_by_id=current_user.id,
    ))
    withdrawal_note = (
        f"Application withdrawn because the applicant accepted another offer "
        f"(offer application #{application.id})."
    )
    # Withdraw the other active applications, each only if it is still in the status we saw.
    for other in Application.query.filter(
        Application.applicant_id == current_user.id,
        Application.id != application.id,
        Application.status.in_(WITHDRAWABLE_STATUSES),
    ).all():
        previous_status = other.status
        if _change_status_if(other.id, previous_status, "Withdrawn"):
            db.session.add(StatusEvent(
                application_id=other.id,
                from_status=previous_status,
                to_status="Withdrawn",
                note=withdrawal_note,
                created_by_id=current_user.id,
            ))

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("You have already accepted an offer. Only one offer can be accepted.", "error")
        return redirect(url_for("main.dashboard"))

    flash("Offer accepted. Your other active applications have been withdrawn.", "success")
    return redirect(url_for("main.dashboard"))


@main_bp.route("/applications/<int:aid>/unaccept-offer", methods=["POST"])
@role_required("applicant")
def unaccept_offer_demo(aid):
    if not current_app.config.get("DEMO_MODE", False):
        abort(404)
    csrf_protect()
    application = db.get_or_404(Application, aid)
    if application.applicant_id != current_user.id:
        abort(403)
    if application.status != "Accepted":
        flash("Only an accepted offer can be reset in demo mode.", "error")
        return redirect(url_for("main.dashboard"))
    if application.vacancy.status == "removed":
        flash("A removed vacancy's offer cannot be reset.", "error")
        return redirect(url_for("main.dashboard"))

    withdrawal_note = (
        f"Application withdrawn because the applicant accepted another offer "
        f"(offer application #{application.id})."
    )
    withdrawal_events = (
        StatusEvent.query.join(Application)
        .filter(
            Application.applicant_id == current_user.id,
            Application.id != application.id,
            StatusEvent.to_status == "Withdrawn",
            StatusEvent.created_by_id == current_user.id,
            StatusEvent.note == withdrawal_note,
        )
        .order_by(StatusEvent.id.desc())
        .all()
    )

    application.status = "Offer"
    db.session.add(StatusEvent(
        application_id=application.id,
        from_status="Accepted",
        to_status="Offer",
        note="Offer acceptance reset for demonstration.",
        created_by_id=current_user.id,
    ))
    restored = 0
    for event in withdrawal_events:
        other = event.application
        if other.status != "Withdrawn":
            continue
        latest_event = (StatusEvent.query.filter_by(application_id=other.id)
                        .order_by(StatusEvent.id.desc()).first())
        if latest_event is None or latest_event.id != event.id:
            continue
        other.status = event.from_status
        db.session.add(StatusEvent(
            application_id=other.id,
            from_status="Withdrawn",
            to_status=event.from_status,
            note="Application restored for demonstration after offer acceptance was reset.",
            created_by_id=current_user.id,
        ))
        restored += 1

    db.session.commit()
    flash(f"Demo reset complete. The offer is available again; {restored} other application(s) were restored.", "success")
    return redirect(url_for("main.dashboard"))


@main_bp.route("/applications/<int:aid>/cv")
@login_required
def application_cv(aid):
    """The CV sent with one application: for the applicant, admins, and staff of that vacancy's employer (R8)."""
    application = db.get_or_404(Application, aid)
    is_owner = current_user.id == application.applicant_id
    is_staff = (current_user.role in ("recruiter", "reviewer") and current_user.employer_id
                and application.vacancy.employer_id == current_user.employer_id)
    # #5 (S): Employer verification gates staff only; applicants and admins retain access.
    if is_staff and (current_user.employer is None or current_user.employer.status != "verified"):
        abort(403)
    if not (is_owner or is_staff or current_user.role == "admin"):
        abort(403)
    filename = application.cv_file
    if not cv_exists(filename):
        abort(404)
    response = send_from_directory(current_app.config["UPLOAD_FOLDER"], filename, as_attachment=True)
    response.headers["Cache-Control"] = "private, no-store"
    return response


# CV upload fix (S): Reserve an upload generation so stale uploads cannot replace newer ones.
def _reserve_cv_upload(user_id):
    result = db.session.execute(
        update(User).where(User.id == user_id).values(
            cv_upload_version=User.cv_upload_version + 1
        )
    )
    if result.rowcount != 1:
        db.session.rollback()
        return None
    generation = db.session.execute(
        select(User.cv_upload_version).where(User.id == user_id)
    ).scalar_one()
    db.session.commit()
    return generation


def _activate_cv_upload(user_id, generation, filename):
    previous_filename = db.session.execute(
        select(User.cv_filename).where(User.id == user_id)
    ).scalar_one()
    result = db.session.execute(
        update(User).where(
            User.id == user_id,
            User.cv_upload_version == generation,
        ).values(cv_filename=filename)
    )
    if result.rowcount != 1:
        db.session.rollback()
        return False, None
    db.session.commit()
    return True, previous_filename


def _remove_cv_file(filename):
    if not filename or Path(filename).name != filename:
        return
    path = Path(current_app.config["UPLOAD_FOLDER"]) / filename
    try:
        path.unlink(missing_ok=True)
    except OSError:
        current_app.logger.exception("Unable to remove obsolete CV file %s", filename)


@main_bp.route("/profile",methods=["GET","POST"])
@role_required("applicant")
def profile():
    if request.method=="POST":
        f=request.files.get("cv")
        if not (f and f.filename):
            flash("Choose a CV file to upload.","error")
            return redirect(url_for("main.profile"))
        ext, error = validate_cv_upload(f)        # type AND file contents, checked before anything is reserved
        if error:
            flash(error,"error")
            return redirect(url_for("main.profile"))
        try:
            generation = _reserve_cv_upload(current_user.id)
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Unable to reserve CV upload for user %s", current_user.id)
            flash("The CV upload could not be started. Please try again.", "error")
            return redirect(url_for("main.profile"))
        if generation is None:
            flash("The CV upload could not be started. Please try again.", "error")
            return redirect(url_for("main.profile"))

        # stage -> validate the whole file -> move into place (app/cv_files.py). The current CV is
        # untouched until _activate_cv_upload below succeeds.
        try:
            stored, error = store_cv(f, current_user.id, "user")
        except OSError:
            current_app.logger.exception("Unable to save CV for user %s", current_user.id)
            flash("The CV could not be saved. Please try again.", "error")
            return redirect(url_for("main.profile"))
        if error:
            flash(error,"error")
            return redirect(url_for("main.profile"))
        try:
            activated, previous_filename = _activate_cv_upload(current_user.id, generation, stored)
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Unable to activate CV for user %s", current_user.id)
            _remove_cv_file(stored)
            flash("The CV could not be saved. Please try again.", "error")
            return redirect(url_for("main.profile"))
        if not activated:
            _remove_cv_file(stored)
            flash("A newer CV upload is already in progress. This older upload was discarded.", "error")
            return redirect(url_for("main.profile"))
        _remove_cv_file(previous_filename)
        flash("CV uploaded to private storage.", "success")
        return redirect(url_for("main.profile"))
    return render_template("profile.html")
def can_view_cv(viewer,applicant_id):
    """R8: the PROFILE CV is private to its owner (and admins). Employers never see it directly:
    they only get the CV the applicant chose to send with each application, via application_cv()."""
    return viewer.id==applicant_id or viewer.role=="admin"
@main_bp.route("/private-cv/<int:uid>")
@login_required
def private_cv(uid):
    if not can_view_cv(current_user,uid): abort(403)   # check permission first so user ids can't be probed
    u=db.get_or_404(User,uid)
    if not u.cv_filename: abort(404)
    response=send_from_directory(current_app.config["UPLOAD_FOLDER"],u.cv_filename,as_attachment=True)
    response.headers["Cache-Control"]="private, no-store"   # don't leave personal data in shared caches
    return response
@main_bp.app_errorhandler(403)
def forbidden(e): return render_template("403.html"),403
@main_bp.app_errorhandler(404)
def not_found(e): return render_template("error.html",code=404,title="We couldn't find that page.",message="The link may be out of date, or the vacancy may have been closed or removed."),404
@main_bp.app_errorhandler(413)
def too_large(e): return render_template("error.html",code=413,title="That file is too large.",message="CVs can be up to 5 MB. Please choose a smaller PDF, DOC or DOCX file."),413
@main_bp.app_errorhandler(400)
def bad_request(e): return render_template("error.html",code=400,title="That request couldn't be processed.",message=getattr(e,"description",None) or "Please go back, reload the page and try again."),400

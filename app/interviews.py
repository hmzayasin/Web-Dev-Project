"""F17 interview booking with a calendar (rule R7: slot availability).

Recruiters publish interview slots for a vacancy. Applicants whose application has reached the
"Interview" stage pick a free slot from a month calendar, and can move or cancel it until
INTERVIEW_CANCEL_HOURS before it starts.

R7 is enforced in the database, not only in the page:
  * a slot can hold at most one application: booking is a conditional UPDATE
    ("... WHERE application_id IS NULL"), so if two applicants click the same time at once,
    exactly one succeeds and the other is told to choose again;
  * an application can hold at most one slot (UNIQUE on application_id);
  * slots for the same vacancy can't overlap, and must be in the future;
  * when an application leaves the interview stage (rejected, withdrawn, vacancy removed),
    its future slot is released automatically (hook on the shared StatusEvent, see notifications.py).
Times are typed and shown in the app timezone and stored in UTC (app/timeutil.py).
"""
import calendar
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app import db
from app.mailer import queue_email
from app.main import role_required
from app.models import Application, User, Vacancy
from app.notifications import AFTER_STATUS_HOOKS, recruiter_emails
from app.timeutil import format_local, local_now, local_to_utc, local_today, to_local, tz_name, utcnow

BOOKABLE_STATUS = "Interview"
MAX_SLOTS_PER_REQUEST = 12


class InterviewSlot(db.Model):
    __tablename__ = "interview_slot"
    id = db.Column(db.Integer, primary_key=True)
    vacancy_id = db.Column(db.Integer, db.ForeignKey("vacancy.id"), nullable=False, index=True)
    starts_at = db.Column(db.DateTime, nullable=False, index=True)          # UTC
    duration_minutes = db.Column(db.Integer, nullable=False, default=45)
    location = db.Column(db.String(200), nullable=False, default="To be confirmed")
    created_by_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), unique=True)   # R7: one slot per application
    booked_at = db.Column(db.DateTime)
    vacancy = db.relationship("Vacancy")
    application = db.relationship("Application", backref=db.backref("interview_slot", uselist=False))

    @property
    def ends_at(self):
        return self.starts_at + timedelta(minutes=self.duration_minutes)


interviews_bp = Blueprint("interviews", __name__)


# ---------------- helpers ----------------
def when(slot):
    return f"{format_local(slot.starts_at, '%A %d %B %Y at %H:%M')} ({tz_name()} time)"


def _month(arg, fallback):
    try:
        year, month = (int(x) for x in (arg or "").split("-"))
        return date(year, month, 1)
    except ValueError:
        return fallback.replace(day=1)


def _calendar_context(month, slots):
    weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(month.year, month.month)
    by_day = {}
    for slot in slots:
        by_day.setdefault(to_local(slot.starts_at).date(), []).append(slot)
    previous = (month - timedelta(days=1)).replace(day=1)
    following = (month + timedelta(days=32)).replace(day=1)
    return {"weeks": weeks, "by_day": by_day, "month": month, "today": local_today(),
            "prev_month": previous.strftime("%Y-%m"), "next_month": following.strftime("%Y-%m")}


def _staff_vacancy(vid):
    vacancy = db.get_or_404(Vacancy, vid)
    if current_user.role != "admin" and (current_user.employer_id is None
                                         or vacancy.employer_id != current_user.employer_id):
        abort(403)
    if vacancy.status == "removed" and current_user.role != "admin":
        abort(404)
    return vacancy


def _own_application(aid):
    application = db.get_or_404(Application, aid)
    if application.applicant_id != current_user.id:
        abort(403)
    return application


def can_change(slot):
    hours = current_app.config.get("INTERVIEW_CANCEL_HOURS", 2)
    return slot.starts_at - utcnow() >= timedelta(hours=hours)


def parse_slot_form(form, now_local=None):
    """Return (list of local start datetimes, duration, location, errors)."""
    errors = []
    now_local = now_local or local_now()
    try:
        first = datetime.strptime(f"{form.get('date', '')} {form.get('time', '')}", "%Y-%m-%d %H:%M")
    except ValueError:
        return [], 0, "", ["Choose a date and a start time."]
    try:
        duration = int(form.get("duration", 45))
        count = int(form.get("count", 1))
    except ValueError:
        return [], 0, "", ["Duration and number of slots must be whole numbers."]
    location = (form.get("location") or "").strip() or "To be confirmed"
    if not 15 <= duration <= 240:
        errors.append("Each interview must last between 15 and 240 minutes.")
    if not 1 <= count <= MAX_SLOTS_PER_REQUEST:
        errors.append(f"Create between 1 and {MAX_SLOTS_PER_REQUEST} slots at a time.")
    if len(location) > 200:
        errors.append("Keep the location under 200 characters.")
    if first <= now_local:
        errors.append("Interview slots must be in the future.")
    starts = [first + timedelta(minutes=duration * i) for i in range(count)] if not errors else []
    return starts, duration, location, errors


def overlaps(vacancy_id, start_utc, duration):
    end = start_utc + timedelta(minutes=duration)
    for slot in InterviewSlot.query.filter(InterviewSlot.vacancy_id == vacancy_id,
                                           InterviewSlot.starts_at < end).all():
        if slot.ends_at > start_utc:
            return slot
    return None


def _release(slot):
    slot.application_id = None
    slot.booked_at = None


def release_when_leaving_interview(status_event, application, session):
    """StatusEvent hook: a rejected/withdrawn/removed application gives its future slot back."""
    if status_event.to_status in (BOOKABLE_STATUS, "Offer"):
        return
    slot = session.query(InterviewSlot).filter_by(application_id=application.id).first()
    if slot is not None and slot.starts_at > utcnow():
        _release(slot)


# ---------------- recruiter side ----------------
@interviews_bp.route("/manage/vacancies/<int:vid>/interviews", methods=["GET", "POST"])
@role_required("recruiter", "reviewer", "admin")
def manage(vid):
    vacancy = _staff_vacancy(vid)
    if request.method == "POST":
        if current_user.role != "recruiter":
            abort(403)
        starts, duration, location, errors = parse_slot_form(request.form)
        created = 0
        for start in starts:
            start_utc = local_to_utc(start)
            clash = overlaps(vacancy.id, start_utc, duration)
            if clash:
                errors.append(f"{start.strftime('%d %b %H:%M')} overlaps the slot at "
                              f"{format_local(clash.starts_at, '%d %b %H:%M')}, so it was skipped.")
                continue
            db.session.add(InterviewSlot(vacancy_id=vacancy.id, starts_at=start_utc, duration_minutes=duration,
                                         location=location, created_by_id=current_user.id))
            db.session.flush()
            created += 1
        db.session.commit()
        for message in errors:
            flash(message, "error")
        if created:
            flash(f"Added {created} interview slot{'s' if created != 1 else ''}.", "success")
        month = starts[0].strftime("%Y-%m") if starts else None
        return redirect(url_for("interviews.manage", vid=vacancy.id, month=month))
    slots = InterviewSlot.query.filter_by(vacancy_id=vacancy.id).order_by(InterviewSlot.starts_at).all()
    upcoming = [s for s in slots if s.starts_at > utcnow()]
    fallback = to_local(upcoming[0].starts_at).date() if upcoming else local_today()
    month = _month(request.args.get("month"), fallback)
    waiting = [a for a in Application.query.filter_by(vacancy_id=vacancy.id, status=BOOKABLE_STATUS).all()
               if a.interview_slot is None]
    return render_template("interviews_manage.html", vacancy=vacancy, slots=slots, upcoming=upcoming,
                           waiting=waiting, can_edit=current_user.role == "recruiter",
                           default_date=(local_today() + timedelta(days=1)).isoformat(),
                           **_calendar_context(month, slots))


@interviews_bp.route("/manage/interviews/<int:sid>/delete", methods=["POST"])
@role_required("recruiter")
def delete_slot(sid):
    slot = db.get_or_404(InterviewSlot, sid)
    _staff_vacancy(slot.vacancy_id)
    if slot.application_id:
        flash("Someone has booked this slot. Cancel the booking first.", "error")
    else:
        db.session.delete(slot)
        db.session.commit()
        flash("Slot deleted.", "success")
    return redirect(url_for("interviews.manage", vid=slot.vacancy_id))


@interviews_bp.route("/manage/interviews/<int:sid>/release", methods=["POST"])
@role_required("recruiter")
def release_slot(sid):
    slot = db.get_or_404(InterviewSlot, sid)
    vacancy = _staff_vacancy(slot.vacancy_id)
    application = slot.application
    if application is not None:
        applicant = application.applicant
        _release(slot)
        queue_email(applicant.email, f"Interview cancelled: {vacancy.title}",
                    f"Hi {applicant.name},\n\n{vacancy.employer.name} cancelled your interview on {when(slot)}. "
                    "Please choose another time on your dashboard.")
        db.session.commit()
        flash("Booking cancelled. The applicant has been emailed and can choose another time.", "success")
    return redirect(url_for("interviews.manage", vid=slot.vacancy_id))


# ---------------- applicant side ----------------
@interviews_bp.route("/applications/<int:aid>/interview")
@role_required("applicant")
def choose(aid):
    application = _own_application(aid)
    booked = application.interview_slot
    free = (InterviewSlot.query.filter(InterviewSlot.vacancy_id == application.vacancy_id,
                                       InterviewSlot.application_id.is_(None),
                                       InterviewSlot.starts_at > utcnow())
            .order_by(InterviewSlot.starts_at).all())
    shown = free + ([booked] if booked else [])
    anchor = booked or (free[0] if free else None)
    fallback = to_local(anchor.starts_at).date() if anchor else local_today()
    month = _month(request.args.get("month"), fallback)
    return render_template("interview_book.html", application=application, booked=booked, free=free,
                           can_book=application.status == BOOKABLE_STATUS,
                           can_change=booked is None or can_change(booked),
                           cancel_hours=current_app.config.get("INTERVIEW_CANCEL_HOURS", 2), when=when,
                           **_calendar_context(month, shown))


@interviews_bp.route("/applications/<int:aid>/interview/book", methods=["POST"])
@role_required("applicant")
def book(aid):
    application = _own_application(aid)
    back = redirect(url_for("interviews.choose", aid=aid))
    if application.status != BOOKABLE_STATUS:
        flash("You can book an interview once the employer invites you to the interview stage.", "error")
        return back
    try:
        slot = db.session.get(InterviewSlot, int(request.form.get("slot_id", "")))
    except ValueError:
        slot = None
    if slot is None or slot.vacancy_id != application.vacancy_id:
        abort(404)
    if slot.starts_at <= utcnow():
        flash("That time has already passed. Please choose another.", "error")
        return back
    current = application.interview_slot
    if current is not None and current.id == slot.id:
        flash("You're already booked into that time.", "success")
        return back
    if current is not None and not can_change(current):
        flash("Your interview starts soon, so it can't be moved now. Message the employer instead.", "error")
        return back
    if current is not None:                    # moving: free the old time first (one slot per application)
        _release(current)
        db.session.flush()
    claimed = db.session.execute(
        update(InterviewSlot).where(InterviewSlot.id == slot.id, InterviewSlot.application_id.is_(None))
        .values(application_id=application.id, booked_at=utcnow())).rowcount
    if claimed != 1:
        db.session.rollback()
        flash("Sorry, someone has just booked that time. Please choose another.", "error")
        return back
    vacancy, applicant = application.vacancy, application.applicant
    queue_email(applicant.email, f"Interview booked: {vacancy.title}",
                f"Hi {applicant.name},\n\nYour interview for {vacancy.title} at {vacancy.employer.name} is on "
                f"{when(slot)}, lasting {slot.duration_minutes} minutes.\nWhere: {slot.location}")
    for email in recruiter_emails(vacancy.employer_id, db.session):
        queue_email(email, f"Interview booked: {applicant.name}, {vacancy.title}",
                    f"{applicant.name} booked the interview slot on {when(slot)} ({slot.location}).")
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Your booking changed in another window. Please check and try again.", "error")
        return back
    flash(f"Interview {'moved to' if current else 'booked for'} {when(slot)}.", "success")
    return back


@interviews_bp.route("/applications/<int:aid>/interview/cancel", methods=["POST"])
@role_required("applicant")
def cancel(aid):
    application = _own_application(aid)
    slot = application.interview_slot
    if slot is None:
        return redirect(url_for("interviews.choose", aid=aid))
    if not can_change(slot):
        flash("Your interview starts soon, so it can't be cancelled now. Message the employer instead.", "error")
        return redirect(url_for("interviews.choose", aid=aid))
    vacancy, applicant = application.vacancy, application.applicant
    _release(slot)
    for email in recruiter_emails(vacancy.employer_id, db.session):
        queue_email(email, f"Interview cancelled: {applicant.name}, {vacancy.title}",
                    f"{applicant.name} cancelled their interview on {when(slot)}. The slot is free again.")
    db.session.commit()
    flash("Your interview booking was cancelled. You can choose another time.", "success")
    return redirect(url_for("interviews.choose", aid=aid))


# ---------------- set-up ----------------
def seed_interview_slots():
    """Demo slots for two Northstar vacancies, with one already booked (runs once)."""
    if InterviewSlot.query.first():
        return
    recruiter = User.query.filter_by(email="recruiter@inrole.demo").first()
    if recruiter is None:
        return
    for title, place in (("Graduate Software Developer", "Video call (link sent by email)"),
                         ("Frontend Developer Intern", "Northstar office, Dublin")):
        vacancy = Vacancy.query.filter_by(title=title).first()
        if vacancy is None:
            continue
        day, made = local_today() + timedelta(days=2), 0
        while made < 3:
            if day.weekday() < 5:
                for hour, minute in ((10, 0), (11, 0), (14, 30)):
                    start = local_to_utc(datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute))
                    db.session.add(InterviewSlot(vacancy_id=vacancy.id, starts_at=start, duration_minutes=45,
                                                 location=place, created_by_id=recruiter.id))
                made += 1
            day += timedelta(days=1)
    db.session.flush()
    noah = User.query.filter_by(email="candidate04@inrole.demo").first()
    graduate = Vacancy.query.filter_by(title="Graduate Software Developer").first()
    if noah and graduate:
        application = Application.query.filter_by(applicant_id=noah.id, vacancy_id=graduate.id,
                                                  status=BOOKABLE_STATUS).first()
        first = (InterviewSlot.query.filter_by(vacancy_id=graduate.id).order_by(InterviewSlot.starts_at).first())
        if application and first:
            first.application_id, first.booked_at = application.id, utcnow()
    db.session.commit()


def init_interviews():
    if release_when_leaving_interview not in AFTER_STATUS_HOOKS:
        AFTER_STATUS_HOOKS.append(release_when_leaving_interview)

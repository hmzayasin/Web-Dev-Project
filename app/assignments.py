"""F19 reviewer assignment.

Recruiters decide which reviewer(s) should look at each application, so reviews are shared out
and nothing is missed. Reviewers get an email (F21) and see their own "Assigned to me" list with
direct links to the feedback page (F15). Assignment is about workload: reviewers of the same
employer can still read every applicant, and only recruiters change application status (R4).
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from app import db
from app.mailer import queue_email
from app.main import role_required
from app.models import Application, User, Vacancy
from app.timeutil import utcnow

FINISHED = ("Rejected", "Withdrawn", "Vacancy withdrawn", "Accepted")
assignments_bp = Blueprint("assignments", __name__)


class ReviewerAssignment(db.Model):
    __tablename__ = "reviewer_assignment"
    __table_args__ = (db.UniqueConstraint("application_id", "reviewer_id", name="uq_assign_once"),)
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False, index=True)
    reviewer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    assigned_by_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    application = db.relationship("Application", backref=db.backref("reviewer_assignments", lazy=True))
    reviewer = db.relationship("User", foreign_keys=[reviewer_id])


def _own_vacancy(vid):
    vacancy = db.get_or_404(Vacancy, vid)
    if current_user.employer_id is None or vacancy.employer_id != current_user.employer_id:
        abort(403)
    if vacancy.status == "removed":
        abort(404)
    return vacancy


@assignments_bp.route("/manage/vacancies/<int:vid>/reviewers")
@role_required("recruiter")
def assign_page(vid):
    vacancy = _own_vacancy(vid)
    applications = (Application.query.filter(Application.vacancy_id == vacancy.id,
                                             Application.status.notin_(FINISHED))
                    .order_by(Application.created_at).all())
    reviewers = User.query.filter_by(employer_id=vacancy.employer_id, role="reviewer").order_by(User.name).all()
    return render_template("assignments.html", vacancy=vacancy, applications=applications, reviewers=reviewers)


@assignments_bp.route("/manage/applications/<int:aid>/assign", methods=["POST"])
@role_required("recruiter")
def assign(aid):
    application = db.get_or_404(Application, aid)
    vacancy = _own_vacancy(application.vacancy_id)
    try:
        reviewer = db.session.get(User, int(request.form.get("reviewer_id", "")))
    except ValueError:
        reviewer = None
    if reviewer is None or reviewer.role != "reviewer" or reviewer.employer_id != vacancy.employer_id:
        flash("Choose a reviewer from your organisation.", "error")
    elif application.status in FINISHED:
        flash("This application is closed.", "error")
    elif ReviewerAssignment.query.filter_by(application_id=aid, reviewer_id=reviewer.id).first():
        flash(f"{reviewer.name} is already assigned.", "success")
    else:
        db.session.add(ReviewerAssignment(application_id=aid, reviewer_id=reviewer.id,
                                          assigned_by_id=current_user.id))
        queue_email(reviewer.email, f"Review requested: {application.applicant.name}, {vacancy.title}",
                    f"Hi {reviewer.name},\n\n{current_user.name} asked you to review {application.applicant.name}'s "
                    f"application for {vacancy.title}.\n\nOpen it: "
                    f"{url_for('moderation.reviewer_feedback', aid=aid, _external=True)}", kind="assignment")
        db.session.commit()
        flash(f"{reviewer.name} has been asked to review {application.applicant.name}.", "success")
    return redirect(url_for("assignments.assign_page", vid=vacancy.id))


@assignments_bp.route("/manage/assignments/<int:asid>/remove", methods=["POST"])
@role_required("recruiter")
def unassign(asid):
    assignment = db.get_or_404(ReviewerAssignment, asid)
    vacancy = _own_vacancy(assignment.application.vacancy_id)
    db.session.delete(assignment)
    db.session.commit()
    flash("Reviewer unassigned.", "success")
    return redirect(url_for("assignments.assign_page", vid=vacancy.id))


@assignments_bp.route("/review/assigned")
@role_required("reviewer")
def assigned_to_me():
    assignments = (ReviewerAssignment.query.filter_by(reviewer_id=current_user.id)
                   .order_by(ReviewerAssignment.created_at.desc()).all())
    # an assignment only counts while the reviewer still works for that employer
    assignments = [a for a in assignments if a.application.vacancy.employer_id == current_user.employer_id]
    return render_template("assigned.html", assignments=assignments, finished=FINISHED)

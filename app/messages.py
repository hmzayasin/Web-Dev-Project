"""F18 private messages (rule R9).

Each application has one private conversation between the applicant and the recruiters of the
employer that owns the vacancy. Nobody else can read it: not other applicants, not other
employers, not reviewers (they give internal feedback instead) and not admins.

  * Messages can be sent while the application is active; once it is rejected, withdrawn or the
    vacancy is removed, the conversation becomes read-only.
  * Opening the conversation marks the other side's messages as read; unread counts are shown on
    the applicant's dashboard and the recruiter's applicant list.
  * The other side gets an email notification (F21).
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app import db
from app.mailer import queue_email
from app.models import Application
from app.notifications import recruiter_emails
from app.timeutil import utcnow

FINISHED = ("Rejected", "Withdrawn", "Vacancy withdrawn")
MAX_LENGTH = 2000

messages_bp = Blueprint("messages", __name__)


class Message(db.Model):
    __tablename__ = "message"
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    read_at = db.Column(db.DateTime)
    sender = db.relationship("User")


def side_of(user, application):
    """'applicant', 'employer' or None (no access)."""
    if user.id == application.applicant_id:
        return "applicant"
    if user.role == "recruiter" and user.employer_id and user.employer_id == application.vacancy.employer_id:
        return "employer"
    return None


def unread_count(application_id, user):
    """Messages in this conversation written by the OTHER side that this user hasn't read."""
    query = Message.query.filter(Message.application_id == application_id, Message.read_at.is_(None))
    application = db.session.get(Application, application_id)
    if application is None:
        return 0
    if user.id == application.applicant_id:
        return query.filter(Message.sender_id != application.applicant_id).count()
    return query.filter(Message.sender_id == application.applicant_id).count()


@messages_bp.route("/applications/<int:aid>/messages", methods=["GET", "POST"])
@login_required
def thread(aid):
    application = db.get_or_404(Application, aid)
    side = side_of(current_user, application)
    if side is None:
        abort(403)
    open_for_messages = application.status not in FINISHED
    if request.method == "POST":
        body = request.form.get("body", "").strip()
        if not open_for_messages:
            flash("This application is closed, so the conversation is read-only.", "error")
        elif not body:
            flash("Write a message before sending.", "error")
        elif len(body) > MAX_LENGTH:
            flash(f"Messages can be up to {MAX_LENGTH} characters.", "error")
        else:
            db.session.add(Message(application_id=application.id, sender_id=current_user.id, body=body))
            vacancy, applicant = application.vacancy, application.applicant
            link = url_for("messages.thread", aid=application.id, _external=True)
            if side == "applicant":
                for email in recruiter_emails(vacancy.employer_id, db.session):
                    queue_email(email, f"New message from {applicant.name}: {vacancy.title}",
                                f"{applicant.name} sent a message about {vacancy.title}.\n\nRead and reply: {link}",
                                kind="message")
            else:
                queue_email(applicant.email, f"New message from {vacancy.employer.name}",
                            f"Hi {applicant.name},\n\n{vacancy.employer.name} sent you a message about your "
                            f"application for {vacancy.title}.\n\nRead and reply: {link}", kind="message")
            db.session.commit()
            flash("Message sent.", "success")
        return redirect(url_for("messages.thread", aid=application.id))
    messages = Message.query.filter_by(application_id=application.id).order_by(Message.created_at, Message.id).all()
    other = [m for m in messages if m.read_at is None and
             ((side == "applicant") != (m.sender_id == application.applicant_id))]
    for message in other:                      # opening the conversation marks the other side's messages read
        message.read_at = utcnow()
    if other:
        db.session.commit()
    return render_template("messages.html", application=application, messages=messages, side=side,
                           open_for_messages=open_for_messages, max_length=MAX_LENGTH)


def init_messages(app):
    app.jinja_env.globals["unread_messages"] = lambda application_id: unread_count(application_id, current_user)

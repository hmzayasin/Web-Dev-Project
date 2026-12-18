"""F21: email notifications generated from status events (R5).

Every status change in InRole (apply, recruiter update, withdraw, vacancy removal, account
deletion) already writes a StatusEvent. Instead of adding email code to each of those routes,
one listener watches for NEW StatusEvents just before they are saved and queues the matching
emails in the same transaction. Any future status change gets notifications automatically, and
nobody else's route code has to change.
"""
from flask import has_request_context, url_for
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.mailer import queue_email
from app.models import Application, StatusEvent, User

_registered = False


def recruiter_emails(employer_id, session):
    return [u.email for u in session.query(User).filter_by(employer_id=employer_id, role="recruiter").all()]


def _link(endpoint, **values):
    if has_request_context():
        return "\n\nOpen InRole: " + url_for(endpoint, _external=True, **values)
    return ""


def emails_for(status_event, application, session):
    """Return (to, subject, body) tuples for one status event."""
    applicant, vacancy = application.applicant, application.vacancy
    title, employer = vacancy.title, vacancy.employer.name
    note = (status_event.note or "").strip()
    by_applicant = status_event.created_by_id == application.applicant_id
    out = []
    if status_event.from_status is None and status_event.to_status == "Submitted":
        out.append((applicant.email, f"Application received: {title}",
                    f"Hi {applicant.name},\n\nWe received your application for {title} at {employer}. "
                    f"You can follow its progress on your dashboard.{_link('main.dashboard')}"))
        for email in recruiter_emails(vacancy.employer_id, session):
            out.append((email, f"New application: {title}",
                        f"{applicant.name} applied for {title}.{_link('vacancies.applicants', vid=vacancy.id)}"))
    elif status_event.to_status == "Accepted" and by_applicant:
        for email in recruiter_emails(vacancy.employer_id, session):
            out.append((email, f"Offer accepted: {applicant.name}, {title}",
                        f"{applicant.name} accepted the offer for {title}.{_link('vacancies.applicants', vid=vacancy.id)}"))
    elif status_event.to_status == "Withdrawn" and by_applicant:
        for email in recruiter_emails(vacancy.employer_id, session):
            out.append((email, f"Application withdrawn: {title}",
                        f"An applicant withdrew their application for {title}.{_link('vacancies.applicants', vid=vacancy.id)}"))
    elif status_event.to_status == "Vacancy withdrawn":
        out.append((applicant.email, f"Vacancy removed: {title}",
                    f"Hi {applicant.name},\n\nThe vacancy {title} at {employer} was removed, so your application "
                    f"has been closed.{(' Reason: ' + note) if note else ''}{_link('main.dashboard')}"))
    elif not by_applicant:
        out.append((applicant.email, f"Update on your application: {title}",
                    f"Hi {applicant.name},\n\nYour application for {title} at {employer} is now: "
                    f"{status_event.to_status}.{(chr(10) * 2 + 'Message from the employer: ' + note) if note else ''}"
                    f"{_link('main.dashboard')}"))
    return out


def _on_before_flush(session, flush_context, instances):
    new_events = [obj for obj in session.new if isinstance(obj, StatusEvent)]
    if not new_events:
        return
    with session.no_autoflush:
        for status_event in new_events:
            application = status_event.application or session.get(Application, status_event.application_id)
            if application is None:
                continue
            for to, subject, body in emails_for(status_event, application, session):
                queue_email(to, subject, body, kind="status", session=session)
            for hook in AFTER_STATUS_HOOKS:              # e.g. release an interview slot
                hook(status_event, application, session)


AFTER_STATUS_HOOKS = []


def init_notifications():
    global _registered
    if not _registered:
        event.listen(Session, "before_flush", _on_before_flush)
        _registered = True

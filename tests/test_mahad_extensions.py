"""Tests for Mahad's extensions: email notifications (F21), forgot password, interview booking (F17, R7),
private messages (F18, R9) and reviewer assignment (F19)."""
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import create_app, db
from app import mailer
from app.assignments import ReviewerAssignment
from app.interviews import InterviewSlot
from app.mailer import OutboxEmail, deliver_pending
from app.messages import Message
from app.models import Application, User, Vacancy
from app.timeutil import local_now, local_today, utcnow

from .conftest import csrf, login, logout, post

PASSWORD = "InRole123!"


# ---------------- helpers ----------------
def uid(app, email):
    with app.app_context():
        return User.query.filter_by(email=email).one().id


def vid(app, title):
    with app.app_context():
        return Vacancy.query.filter_by(title=title).one().id


def aid(app, email, title):
    with app.app_context():
        user = User.query.filter_by(email=email).one()
        vacancy = Vacancy.query.filter_by(title=title).one()
        return Application.query.filter_by(applicant_id=user.id, vacancy_id=vacancy.id).one().id


def emails_to(app, address, subject_part=""):
    with app.app_context():
        return [e for e in OutboxEmail.query.filter_by(to_address=address).all() if subject_part in e.subject]


def set_status(app, application_id, status):
    with app.app_context():
        db.session.get(Application, application_id).status = status
        db.session.commit()


def json_status(client, application_id, status, note=""):
    token = csrf(client)
    return client.post(f"/applications/{application_id}/status", json={"status": status, "note": note},
                       headers={"X-CSRFToken": token})


def logged_in(client):
    with client.session_transaction() as session:
        return session.get("_user_id")


def send_message(client, application_id, body, idempotency_key, follow_redirects=False):
    return post(client, f"/applications/{application_id}/messages", {
        "body": body,
        "idempotency_key": idempotency_key,
    }, follow_redirects=follow_redirects)


# =============================== F21 notifications ===============================
def test_applying_emails_the_applicant_and_the_recruiters(app, client):
    with app.app_context():
        user = User.query.filter_by(email="applicant@inrole.demo").one()
        user.cv_filename = "user_profile.pdf"
        db.session.commit()
    (Path(app.config["UPLOAD_FOLDER"]) / "user_profile.pdf").write_bytes(b"%PDF-1.4 cv")
    login(client, "applicant@inrole.demo")
    post(client, f"/jobs/{vid(app, 'Junior Data Analyst')}/apply", {"cv_choice": "profile"},
         content_type="multipart/form-data")
    assert emails_to(app, "applicant@inrole.demo", "Application received")
    assert emails_to(app, "recruiter@inrole.demo", "New application")


def test_status_update_emails_the_applicant_with_the_message(app, client):
    application_id = aid(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    assert json_status(client, application_id, "Under review", "Thanks, we're reading it now.").status_code == 200
    sent = emails_to(app, "candidate01@inrole.demo", "Update on your application")
    assert sent and "Under review" in sent[0].body and "reading it now" in sent[0].body


def test_withdrawal_emails_the_recruiters(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")
    post(client, f"/applications/{application_id}/withdraw")
    assert emails_to(app, "recruiter@inrole.demo", "Application withdrawn")
    assert not emails_to(app, "applicant@inrole.demo", "Update on your application")


def test_vacancy_removal_emails_active_applicants(app, client):
    login(client, "admin@inrole.demo")
    post(client, "/moderation/action", {"target_type": "vacancy", "target_id": vid(app, "Graduate Software Developer"),
                                        "action": "remove", "reason": "Misleading salary"})
    sent = emails_to(app, "candidate01@inrole.demo", "Vacancy removed")
    assert sent and "Misleading salary" in sent[0].body
    assert not emails_to(app, "candidate08@inrole.demo", "Vacancy removed")      # already rejected


def test_outbox_page_is_admin_only(app, client):
    login(client, "recruiter@inrole.demo")
    assert client.get("/admin/outbox").status_code == 403
    logout(client)
    login(client, "admin@inrole.demo")
    assert client.get("/admin/outbox").status_code == 200


class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, message):
        FakeSMTP.sent.append(message)


def test_emails_are_delivered_when_a_mail_server_is_configured(app, monkeypatch):
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    app.config["MAIL_SERVER"] = "smtp.example.com"
    FakeSMTP.sent = []
    with app.app_context():
        mailer.queue_email("someone@example.com", "Hello", "Body")
        db.session.commit()
        assert deliver_pending() == 1
        assert OutboxEmail.query.filter_by(to_address="someone@example.com").one().sent_at is not None
    assert FakeSMTP.sent[0]["To"] == "someone@example.com"


def test_emails_stay_pending_when_the_mail_server_is_down(app, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("connection refused")
    monkeypatch.setattr(mailer.smtplib, "SMTP", broken)
    app.config["MAIL_SERVER"] = "smtp.example.com"
    with app.app_context():
        mailer.queue_email("someone@example.com", "Hello", "Body")
        db.session.commit()
        assert deliver_pending() == 0
        email = OutboxEmail.query.filter_by(to_address="someone@example.com").one()
        assert email.sent_at is None and "connection refused" in email.last_error


def test_concurrent_workers_do_not_send_an_email_twice(app, monkeypatch):
    entered_send = threading.Event()
    finish_send = threading.Event()
    worker_results = []
    worker_errors = []

    class BlockingSMTP(FakeSMTP):
        def send_message(self, message):
            FakeSMTP.sent.append(message)
            entered_send.set()
            if not finish_send.wait(timeout=5):
                raise TimeoutError("test SMTP send was not released")

    monkeypatch.setattr(mailer.smtplib, "SMTP", BlockingSMTP)
    app.config["MAIL_SERVER"] = "smtp.example.com"
    FakeSMTP.sent = []
    with app.app_context():
        mailer.queue_email("someone@example.com", "Hello", "Body")
        db.session.commit()

    def first_worker():
        try:
            with app.app_context():
                worker_results.append(deliver_pending())
        except Exception as error:
            worker_errors.append(error)

    worker = threading.Thread(target=first_worker)
    worker.start()
    try:
        assert entered_send.wait(timeout=5)
        with app.app_context():
            assert deliver_pending() == 0
    finally:
        finish_send.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert not worker_errors
    assert worker_results == [1]
    assert len(FakeSMTP.sent) == 1


def test_expired_outbox_claim_can_be_retried(app, monkeypatch):
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    app.config["MAIL_SERVER"] = "smtp.example.com"
    FakeSMTP.sent = []
    with app.app_context():
        email = mailer.queue_email("someone@example.com", "Hello", "Body")
        email.claim_token = "abandoned-worker"
        email.claimed_until = utcnow() - timedelta(seconds=1)
        db.session.commit()

        assert deliver_pending() == 1
        email = OutboxEmail.query.filter_by(to_address="someone@example.com").one()
        assert email.sent_at is not None
        assert email.claim_token is None
        assert len(FakeSMTP.sent) == 1


def test_without_a_mail_server_nothing_is_sent(app):
    with app.app_context():
        mailer.queue_email("someone@example.com", "Hello", "Body")
        db.session.commit()
        assert deliver_pending() == 0


# =============================== forgot password ===============================
def reset_token(app, email="applicant@inrole.demo"):
    sent = emails_to(app, email, "Reset your InRole password")
    return re.search(r"/auth/reset/(\S+)", sent[-1].body).group(1)


def test_forgot_password_sends_a_link_and_reset_works_once(app, client):
    response = post(client, "/auth/forgot", {"email": "applicant@inrole.demo"}, follow_redirects=True)
    assert "If that email belongs to an InRole account" in response.get_data(as_text=True)
    token = reset_token(app)
    assert client.get(f"/auth/reset/{token}").status_code == 200
    assert post(client, f"/auth/reset/{token}", {"password": "fresh-pass-1", "confirm_password": "fresh-pass-1"}).status_code == 302
    login(client, "applicant@inrole.demo", "fresh-pass-1")
    assert logged_in(client)
    logout(client)
    assert client.get(f"/auth/reset/{token}").status_code == 410            # used: the password changed


def test_unknown_email_gets_the_same_answer_and_no_email(app, client):
    known = post(client, "/auth/forgot", {"email": "applicant@inrole.demo"}, follow_redirects=True).get_data(as_text=True)
    unknown = post(client, "/auth/forgot", {"email": "nobody@nowhere.ie"}, follow_redirects=True).get_data(as_text=True)
    assert "If that email belongs" in known and "If that email belongs" in unknown
    assert not emails_to(app, "nobody@nowhere.ie")


def test_expired_and_tampered_reset_links_fail(app, client):
    post(client, "/auth/forgot", {"email": "applicant@inrole.demo"})
    token = reset_token(app)
    assert client.get(f"/auth/reset/{token}x").status_code == 410
    app.config["PASSWORD_RESET_MINUTES"] = -1
    assert client.get(f"/auth/reset/{token}").status_code == 410


def test_reset_needs_matching_long_password(app, client):
    post(client, "/auth/forgot", {"email": "applicant@inrole.demo"})
    token = reset_token(app)
    assert post(client, f"/auth/reset/{token}", {"password": "short", "confirm_password": "short"}).status_code == 400
    assert post(client, f"/auth/reset/{token}", {"password": "longenough1", "confirm_password": "different1"}).status_code == 400


def test_reset_emails_are_limited_per_hour(app, client):
    for _ in range(5):
        post(client, "/auth/forgot", {"email": "applicant@inrole.demo"})
    assert len(emails_to(app, "applicant@inrole.demo", "Reset your InRole password")) == 3


# =============================== F17 interview booking ===============================
def free_slot(app, title, skip=0):
    with app.app_context():
        slots = (InterviewSlot.query.filter_by(vacancy_id=Vacancy.query.filter_by(title=title).one().id,
                                               application_id=None).order_by(InterviewSlot.starts_at).all())
        return slots[skip].id


def slot_holder(app, slot_id):
    with app.app_context():
        return db.session.get(InterviewSlot, slot_id).application_id


def test_demo_slots_exist_and_recruiter_sees_the_calendar(app, client):
    login(client, "recruiter@inrole.demo")
    html = client.get(f"/manage/vacancies/{vid(app, 'Graduate Software Developer')}/interviews").get_data(as_text=True)
    assert 'class="cal-grid"' in html and "Noah" in html


def test_applicant_can_only_book_at_the_interview_stage(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")      # Shortlisted
    slot = free_slot(app, "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")
    post(client, f"/applications/{application_id}/interview/book", {"slot_id": slot})
    assert slot_holder(app, slot) is None


def test_book_move_and_cancel(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    set_status(app, application_id, "Interview")
    first, second = free_slot(app, "Frontend Developer Intern"), free_slot(app, "Frontend Developer Intern", 1)
    login(client, "applicant@inrole.demo")
    assert 'class="cal-grid"' in client.get(f"/applications/{application_id}/interview").get_data(as_text=True)
    post(client, f"/applications/{application_id}/interview/book", {"slot_id": first})
    assert slot_holder(app, first) == application_id
    assert emails_to(app, "applicant@inrole.demo", "Interview booked")
    assert emails_to(app, "recruiter@inrole.demo", "Interview booked")
    post(client, f"/applications/{application_id}/interview/book", {"slot_id": second})         # move
    assert slot_holder(app, first) is None and slot_holder(app, second) == application_id
    post(client, f"/applications/{application_id}/interview/cancel")
    assert slot_holder(app, second) is None


def test_a_slot_can_only_be_booked_once(app, client):
    with app.app_context():
        noahs = InterviewSlot.query.filter(InterviewSlot.application_id.isnot(None)).one()   # seeded booking
        taken, noah_app = noahs.id, noahs.application_id
    dara = aid(app, "candidate14@inrole.demo", "Graduate Software Developer")                # also at Interview
    login(client, "candidate14@inrole.demo")
    response = post(client, f"/applications/{dara}/interview/book", {"slot_id": taken}, follow_redirects=True)
    assert "someone has just booked that time" in response.get_data(as_text=True)
    assert slot_holder(app, taken) == noah_app


def test_cannot_book_another_vacancys_slot_or_someone_elses_application(app, client):
    dara = aid(app, "candidate14@inrole.demo", "Graduate Software Developer")
    login(client, "candidate14@inrole.demo")
    assert post(client, f"/applications/{dara}/interview/book",
                {"slot_id": free_slot(app, "Frontend Developer Intern")}).status_code == 404
    noah = aid(app, "candidate04@inrole.demo", "Graduate Software Developer")
    assert client.get(f"/applications/{noah}/interview").status_code == 403


def test_cannot_cancel_close_to_the_start(app, client):
    noah = aid(app, "candidate04@inrole.demo", "Graduate Software Developer")
    with app.app_context():
        slot = InterviewSlot.query.filter_by(application_id=noah).one()
        slot.starts_at = utcnow() + timedelta(hours=1)
        db.session.commit()
        slot_id = slot.id
    login(client, "candidate04@inrole.demo")
    post(client, f"/applications/{noah}/interview/cancel")
    assert slot_holder(app, slot_id) == noah


def test_recruiter_adds_back_to_back_slots_without_overlaps(app, client):
    graduate = vid(app, "Graduate Software Developer")
    day = (local_today() + timedelta(days=20)).isoformat()
    form = {"date": day, "time": "09:00", "duration": "30", "count": "3", "location": "Room 2"}
    login(client, "recruiter@inrole.demo")
    with app.app_context():
        before = InterviewSlot.query.filter_by(vacancy_id=graduate).count()
    post(client, f"/manage/vacancies/{graduate}/interviews", form)
    post(client, f"/manage/vacancies/{graduate}/interviews", form)                # same times again: skipped
    with app.app_context():
        assert InterviewSlot.query.filter_by(vacancy_id=graduate).count() == before + 3


def test_slots_must_be_in_the_future(app, client):
    graduate = vid(app, "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    with app.app_context():
        before = InterviewSlot.query.count()
    post(client, f"/manage/vacancies/{graduate}/interviews",
         {"date": (local_today() - timedelta(days=1)).isoformat(), "time": "10:00", "duration": "30", "count": "1"})
    with app.app_context():
        assert InterviewSlot.query.count() == before


def test_recruiter_cancels_a_booking_and_cannot_delete_a_booked_slot(app, client):
    noah = aid(app, "candidate04@inrole.demo", "Graduate Software Developer")
    with app.app_context():
        slot_id = InterviewSlot.query.filter_by(application_id=noah).one().id
    login(client, "recruiter@inrole.demo")
    post(client, f"/manage/interviews/{slot_id}/delete")
    assert slot_holder(app, slot_id) == noah
    post(client, f"/manage/interviews/{slot_id}/release")
    assert slot_holder(app, slot_id) is None
    assert emails_to(app, "candidate04@inrole.demo", "Interview cancelled")


def test_rejecting_an_interviewee_frees_their_slot(app, client):
    noah = aid(app, "candidate04@inrole.demo", "Graduate Software Developer")
    with app.app_context():
        slot_id = InterviewSlot.query.filter_by(application_id=noah).one().id
    login(client, "recruiter@inrole.demo")
    assert json_status(client, noah, "Rejected", "We chose another candidate.").status_code == 200
    assert slot_holder(app, slot_id) is None


def test_other_employers_cannot_see_the_interview_calendar(app, client):
    login(client, "pending.recruiter@inrole.demo")
    assert client.get(f"/manage/vacancies/{vid(app, 'Graduate Software Developer')}/interviews").status_code == 403


# =============================== F18 private messages ===============================
def test_applicant_and_recruiter_exchange_messages(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")
    send_message(client, application_id, "Is the role open to part-time?", "applicant-message-key-0001")
    assert emails_to(app, "recruiter@inrole.demo", "New message")
    logout(client)
    login(client, "recruiter@inrole.demo")
    applicants = client.get(f"/manage/vacancies/{vid(app, 'Frontend Developer Intern')}/applicants").get_data(as_text=True)
    assert "1 new" in applicants
    thread = client.get(f"/applications/{application_id}/messages").get_data(as_text=True)
    assert "Is the role open to part-time?" in thread
    with app.app_context():
        assert Message.query.filter_by(application_id=application_id).one().read_at is not None
    send_message(client, application_id, "Yes, 3 days a week works.", "recruiter-message-key-0001")
    assert emails_to(app, "applicant@inrole.demo", "New message")


@pytest.mark.parametrize("email", ["reviewer@inrole.demo", "admin@inrole.demo", "candidate01@inrole.demo",
                                   "pending.recruiter@inrole.demo"])
def test_messages_are_private(app, client, email):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, email)
    assert client.get(f"/applications/{application_id}/messages").status_code == 403


def test_closed_application_is_read_only(app, client):
    rejected = aid(app, "candidate08@inrole.demo", "Graduate Software Developer")
    login(client, "candidate08@inrole.demo")
    send_message(client, rejected, "Can you reconsider?", "closed-message-key-000001")
    with app.app_context():
        assert Message.query.filter_by(application_id=rejected).count() == 0


def test_message_form_includes_an_idempotency_key(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")

    html = client.get(f"/applications/{application_id}/messages").get_data(as_text=True)
    assert 'name="idempotency_key"' in html
    assert "data-message-idempotency-key" in html
    assert "js/messages.js" in html


def test_message_without_idempotency_key_is_rejected(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")

    response = post(client, f"/applications/{application_id}/messages", {"body": "Hello"})
    assert response.status_code == 302
    with app.app_context():
        assert Message.query.filter_by(application_id=application_id).count() == 0
        assert OutboxEmail.query.filter_by(kind="message").count() == 0


@pytest.mark.parametrize("body", ["", "   ", "x" * 2001])
def test_empty_or_too_long_messages_are_refused(app, client, body):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    login(client, "applicant@inrole.demo")
    send_message(client, application_id, body, "invalid-message-key-0001")
    with app.app_context():
        assert Message.query.count() == 0


def test_message_retry_with_same_key_does_not_duplicate_message_or_email(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    key = "retry-message-key-000001"
    login(client, "applicant@inrole.demo")

    send_message(client, application_id, "Is the role open to part-time?", key)
    send_message(client, application_id, "Is the role open to part-time?", key)

    with app.app_context():
        messages = Message.query.filter_by(
            application_id=application_id, idempotency_key=key
        ).all()
        assert len(messages) == 1
        assert OutboxEmail.query.filter_by(
            to_address="recruiter@inrole.demo",
            kind="message",
        ).count() == 1


def test_reusing_message_key_with_different_content_is_rejected(app, client):
    application_id = aid(app, "applicant@inrole.demo", "Frontend Developer Intern")
    key = "conflicting-message-key-01"
    login(client, "applicant@inrole.demo")

    send_message(client, application_id, "First message", key)
    response = send_message(client, application_id, "Different message", key, follow_redirects=True)
    assert b"already used for different content" in response.data

    with app.app_context():
        messages = Message.query.filter_by(
            application_id=application_id, idempotency_key=key
        ).all()
        assert len(messages) == 1
        assert messages[0].body == "First message"
        assert OutboxEmail.query.filter_by(kind="message").count() == 1


def test_concurrent_duplicate_message_requests_create_one_message_and_notification(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    upload_folder = tmp_path / "uploads"
    upload_folder.mkdir()
    database_path = (tmp_path / "concurrent-messages.sqlite").as_posix()
    concurrent_app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path}",
        "UPLOAD_FOLDER": str(upload_folder),
    })
    application_id = aid(concurrent_app, "applicant@inrole.demo", "Frontend Developer Intern")

    clients = [concurrent_app.test_client(), concurrent_app.test_client()]
    for client in clients:
        login(client, "applicant@inrole.demo")

    barrier = Barrier(2)

    def submit(client):
        barrier.wait(timeout=5)
        return send_message(client, application_id, "Same request", "simultaneous-message-key")

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(submit, clients))
    assert all(response.status_code == 302 for response in responses)

    with concurrent_app.app_context():
        assert Message.query.filter_by(idempotency_key="simultaneous-message-key").count() == 1
        assert OutboxEmail.query.filter_by(kind="message").count() == 1


# =============================== F19 reviewer assignment ===============================
def test_recruiter_assigns_a_reviewer_who_sees_it_in_their_list(app, client):
    application_id = aid(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    assert client.get(f"/manage/vacancies/{vid(app, 'Graduate Software Developer')}/reviewers").status_code == 200
    post(client, f"/manage/applications/{application_id}/assign", {"reviewer_id": uid(app, "reviewer@inrole.demo")})
    post(client, f"/manage/applications/{application_id}/assign", {"reviewer_id": uid(app, "reviewer@inrole.demo")})
    with app.app_context():
        assert ReviewerAssignment.query.filter_by(application_id=application_id).count() == 1
    assert emails_to(app, "reviewer@inrole.demo", "Review requested")
    logout(client)
    login(client, "reviewer@inrole.demo")
    assert "Aoife Murphy" in client.get("/review/assigned").get_data(as_text=True)


def test_only_reviewers_of_the_same_employer_can_be_assigned(app, client):
    application_id = aid(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    for other in ("pending.recruiter@inrole.demo", "applicant@inrole.demo", "recruiter@inrole.demo"):
        post(client, f"/manage/applications/{application_id}/assign", {"reviewer_id": uid(app, other)})
    with app.app_context():
        assert ReviewerAssignment.query.count() == 0


def test_unassign(app, client):
    application_id = aid(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    post(client, f"/manage/applications/{application_id}/assign", {"reviewer_id": uid(app, "reviewer@inrole.demo")})
    with app.app_context():
        assignment_id = ReviewerAssignment.query.one().id
    post(client, f"/manage/assignments/{assignment_id}/remove")
    with app.app_context():
        assert ReviewerAssignment.query.count() == 0


def test_assignment_pages_are_protected(app, client):
    graduate = vid(app, "Graduate Software Developer")
    login(client, "pending.recruiter@inrole.demo")
    assert client.get(f"/manage/vacancies/{graduate}/reviewers").status_code == 403
    logout(client)
    login(client, "applicant@inrole.demo")
    assert client.get("/review/assigned").status_code == 403

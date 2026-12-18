"""Tests for S's issue: safe email delivery with several workers (leases) and honest delivery guarantees.

What is guaranteed: an email is claimed by one worker at a time, and an abandoned claim is retried
after the lease runs out. What is NOT guaranteed (plain SMTP): exactly-once delivery. A crash after the
mail server accepted a message but before it was recorded as sent means it is sent again, which is why
every attempt carries the same Message-ID so the duplicate can be recognised."""
import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, inspect, text

from app import create_app, db, mailer
from app.mailer import OutboxEmail, deliver_pending
from app.schema_migrations import upgrade_schema
from app.timeutil import utcnow

from .conftest import login


class WorkerKilled(BaseException):
    """Stands in for the process being killed: nothing in the app is allowed to catch it."""


class FakeSMTP:
    """Records messages. `delay` slows each send so that concurrent workers really overlap."""
    sent = []
    delay = 0
    refuse = set()
    during_send = None            # optional callback(message) run while a send is "in flight"
    lock = threading.Lock()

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
        time.sleep(FakeSMTP.delay)
        if FakeSMTP.during_send:
            FakeSMTP.during_send(message)
        if message["To"] in FakeSMTP.refuse:
            raise mailer.smtplib.SMTPRecipientsRefused({message["To"]: (550, b"no such user")})
        with FakeSMTP.lock:
            FakeSMTP.sent.append(message)


@pytest.fixture(autouse=True)
def reset_fake():
    FakeSMTP.sent, FakeSMTP.delay, FakeSMTP.refuse, FakeSMTP.during_send = [], 0, set(), None


@pytest.fixture
def mail_app(app, monkeypatch):
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    app.config["MAIL_SERVER"] = "smtp.example.com"
    return app


def queue(count, prefix="person"):
    for number in range(count):
        mailer.queue_email(f"{prefix}{number}@example.com", f"Subject {number}", "Body")
    db.session.commit()


def row(address):
    return OutboxEmail.query.filter_by(to_address=address).one()


def hold(address, seconds, token="another-worker", attempts=1):
    """Make `address` look claimed by another worker whose lease ends `seconds` from now (negative = already over)."""
    email = row(address)
    email.claim_token, email.claimed_until, email.attempts = token, utcnow() + timedelta(seconds=seconds), attempts
    db.session.commit()


# ------------------------------ claiming ------------------------------
def test_an_email_is_claimed_with_an_attempt_and_a_lease_while_it_is_being_sent(mail_app):
    seen = []

    def look(message):
        with mail_app.app_context():
            email = row("person0@example.com")
            seen.append((email.attempts, email.claim_token, email.claimed_until))

    FakeSMTP.during_send = look
    with mail_app.app_context():
        queue(1)
        before = utcnow()
    with mail_app.app_context():
        assert deliver_pending() == 1
    (attempts, token, until), = seen
    assert attempts == 1 and token
    assert before + timedelta(seconds=250) < until < utcnow() + timedelta(seconds=350)     # about MAIL_LEASE_SECONDS
    with mail_app.app_context():
        done = row("person0@example.com")
        assert done.sent_at and done.claim_token is None and done.claimed_until is None


def test_sent_emails_are_never_sent_again(mail_app):
    with mail_app.app_context():
        queue(2)
        assert deliver_pending() == 2
        assert deliver_pending() == 0
    assert len(FakeSMTP.sent) == 2


def test_emails_are_sent_oldest_first(mail_app):
    with mail_app.app_context():
        queue(4)
        assert deliver_pending(limit=2) == 2
    assert [m["To"] for m in FakeSMTP.sent] == ["person0@example.com", "person1@example.com"]


# ------------------------------ concurrent workers ------------------------------
def test_three_workers_delivering_at_once_never_send_the_same_email(tmp_path, monkeypatch):
    """Real threads and a real (file) SQLite database, with slow sends so the workers overlap."""
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'mail.db'}",
                      "UPLOAD_FOLDER": str(tmp_path / "up"), "MAIL_SERVER": "smtp.example.com"})
    with app.app_context():
        queue(12, prefix="race")
    FakeSMTP.delay = 0.02
    totals, errors = [], []

    def worker():
        try:
            with app.app_context():
                for _ in range(3):                           # small batches: the workers must share the work
                    totals.append(deliver_pending(limit=5))
        except Exception as error:                           # a failed thread must fail the test
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    recipients = [message["To"] for message in FakeSMTP.sent]
    assert sorted(recipients) == sorted(f"race{n}@example.com" for n in range(12))    # all sent, each ONCE
    assert sum(totals) == 12
    with app.app_context():
        assert OutboxEmail.query.filter(OutboxEmail.sent_at.is_(None)).count() == 0


def test_a_worker_skips_an_email_another_worker_holds(mail_app):
    with mail_app.app_context():
        queue(1)
        hold("person0@example.com", seconds=120)       # worker A claimed it and is "busy" sending
        assert deliver_pending() == 0                  # worker B must not send it
    assert FakeSMTP.sent == []


# ------------------------------ abandoned claims ------------------------------
def test_an_abandoned_claim_is_retried_after_the_lease_expires(mail_app):
    with mail_app.app_context():
        queue(1)
        hold("person0@example.com", seconds=-60)       # worker died; its lease ended a minute ago
        assert deliver_pending() == 1                  # a later worker picks it up
        email = row("person0@example.com")
        assert email.sent_at is not None and email.attempts == 2 and email.claimed_until is None
    assert len(FakeSMTP.sent) == 1


def test_a_worker_that_lost_its_lease_mid_send_does_not_overwrite_the_new_owner(mail_app):
    """A is slow; its lease ends and B takes over. A's late 'sent' record must not erase B's claim."""
    def lease_taken_over(message):
        with mail_app.app_context():
            email = row("person0@example.com")
            email.claim_token, email.claimed_until = "worker-b", utcnow() + timedelta(seconds=300)
            db.session.commit()

    FakeSMTP.during_send = lease_taken_over
    with mail_app.app_context():
        queue(1)
        assert deliver_pending() == 0                  # A is not told it succeeded: it no longer owns the email
        email = row("person0@example.com")
        assert email.sent_at is None and email.claim_token == "worker-b"       # B's claim is untouched


def test_giving_up_after_five_attempts(mail_app):
    with mail_app.app_context():
        queue(1)
        hold("person0@example.com", seconds=-1, attempts=5)
        assert deliver_pending() == 0                  # it is no longer retried
    assert FakeSMTP.sent == []


# ------------------------------ crash after send ------------------------------
def test_crash_after_smtp_accepts_means_the_email_is_sent_again_with_the_same_message_id(mail_app):
    """The documented limit of at-least-once delivery, shown on purpose."""
    def killed_right_after_the_server_accepted(message):
        FakeSMTP.sent.append(message)                  # the server has the message ...
        raise WorkerKilled()                           # ... and the worker dies before recording it

    FakeSMTP.during_send = killed_right_after_the_server_accepted
    with mail_app.app_context():
        queue(1)
        with pytest.raises(WorkerKilled):
            deliver_pending()
        db.session.rollback()
        email = row("person0@example.com")
        assert len(FakeSMTP.sent) == 1 and email.sent_at is None              # sent, but never recorded
        email.claimed_until = utcnow() - timedelta(seconds=1)                 # time passes: the lease expires
        db.session.commit()

    FakeSMTP.during_send = None                        # a healthy worker runs next
    with mail_app.app_context():
        assert deliver_pending() == 1                  # retried, as documented ...
    assert len(FakeSMTP.sent) == 2                     # ... so the recipient got it twice: SMTP cannot prevent that
    first, second = FakeSMTP.sent[0], FakeSMTP.sent[1]
    assert first["Message-ID"] and first["X-InRole-Outbox-Id"]               # the ids really are there
    assert first["Message-ID"] == second["Message-ID"]                         # ... but both attempts carry one id,
    assert first["X-InRole-Outbox-Id"] == second["X-InRole-Outbox-Id"]         # so the duplicate can be recognised


def test_every_email_has_its_own_stable_message_id(mail_app):
    with mail_app.app_context():
        queue(3)
        deliver_pending()
    ids = {message["Message-ID"] for message in FakeSMTP.sent}
    assert len(ids) == 3 and all(i.startswith("<outbox-") and i.endswith("@inrole.local>") for i in ids)


# ------------------------------ SMTP down / refused ------------------------------
def test_when_the_server_is_down_emails_are_released_and_recover_later(mail_app, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("connection refused")
    monkeypatch.setattr(mailer.smtplib, "SMTP", broken)
    with mail_app.app_context():
        queue(2)
        assert deliver_pending() == 0
        for email in OutboxEmail.query.all():
            assert email.sent_at is None and "connection refused" in email.last_error
            assert email.claim_token is None and email.attempts == 1           # free to retry straight away
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)                      # the server comes back
    with mail_app.app_context():
        assert deliver_pending() == 2
        assert OutboxEmail.query.filter(OutboxEmail.sent_at.is_(None)).count() == 0
        assert row("person0@example.com").last_error is None


def test_one_refused_recipient_does_not_block_the_others(mail_app):
    FakeSMTP.refuse = {"person1@example.com"}
    with mail_app.app_context():
        queue(3)
        assert deliver_pending() == 2
        bad = row("person1@example.com")
        assert bad.sent_at is None and "550" in bad.last_error and bad.claim_token is None
        assert row("person0@example.com").sent_at and row("person2@example.com").sent_at
    FakeSMTP.refuse = set()
    with mail_app.app_context():
        assert deliver_pending() == 1                                          # the refused one is retried later


def test_without_a_mail_server_nothing_is_claimed(app):
    with app.app_context():
        queue(1)
        assert deliver_pending() == 0
        assert row("person0@example.com").claim_token is None and row("person0@example.com").attempts == 0


# ------------------------------ admin page and migration ------------------------------
def test_outbox_page_shows_claimed_and_given_up_emails(mail_app, client):
    with mail_app.app_context():
        queue(2)
        hold("person0@example.com", seconds=120)
        hold("person1@example.com", seconds=-1, attempts=5)
    login(client, "admin@inrole.demo")
    page = client.get("/admin/outbox").get_data(as_text=True)
    assert "Sending" in page and "Gave up" in page


def test_upgrade_adds_lease_columns_to_an_existing_outbox_table():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE outbox_email (id INTEGER PRIMARY KEY, to_address VARCHAR(150) NOT NULL)"))
            connection.execute(text("INSERT INTO outbox_email (id, to_address) VALUES (1, 'a@example.com')"))
        upgrade_schema(engine)
        upgrade_schema(engine)                                                  # safe to run twice
        assert {"claim_token", "claimed_until"} <= {c["name"] for c in inspect(engine).get_columns("outbox_email")}
        with engine.connect() as connection:
            assert connection.execute(text("SELECT claim_token, claimed_until FROM outbox_email")).one() == (None, None)
    finally:
        engine.dispose()

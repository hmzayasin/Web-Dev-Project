"""Email for InRole (F21 notifications, password reset, invites).

Every email is first written to the OutboxEmail table in the SAME database transaction as the
change that caused it (the "transactional outbox" pattern). So:
  * an email is never sent for a change that was rolled back, and
  * an email stays pending when the mail server is down and is retried up to five times.

Delivery: if MAIL_SERVER is configured (see config.py / README), pending emails are sent over SMTP
after each request and with  flask --app run send-emails . Without a mail server (the default for
the demo) emails are only stored, and an admin can read them on the Outbox page.
"""
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from email.utils import parseaddr
from uuid import uuid4

import click
from flask import Blueprint, current_app, render_template
from sqlalchemy import select, update

from app import db
from app.main import role_required
from app.timeutil import utcnow

mail_bp = Blueprint("mail", __name__)


MAX_ATTEMPTS = 5          # an email is tried at most this many times


class OutboxEmail(db.Model):
    __tablename__ = "outbox_email"
    id = db.Column(db.Integer, primary_key=True)
    to_address = db.Column(db.String(150), nullable=False, index=True)
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    kind = db.Column(db.String(40), default="notification", index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    sent_at = db.Column(db.DateTime)
    attempts = db.Column(db.Integer, default=0)
    last_error = db.Column(db.Text)
    claim_token = db.Column(db.String(36), index=True)
    claimed_until = db.Column(db.DateTime, index=True)


def deliverable(address):
    """Skip anonymised (deleted) accounts and obviously invalid addresses."""
    return bool(address) and "@" in address and not address.endswith("@deleted.inrole")


def queue_email(to_address, subject, body, kind="notification", session=None):
    """Add an email to the outbox. It is saved when the current transaction commits."""
    if not deliverable(to_address):
        return None
    email = OutboxEmail(to_address=to_address, subject=subject[:200], body=body, kind=kind)
    (session or db.session).add(email)
    return email


def idempotency_key(email):
    """One stable id per outbox row, identical on every delivery attempt of that email.

    Plain SMTP has no idempotency-key API, so exactly-once delivery is impossible: if the server
    accepts a message and this process dies before recording it as sent, the retry is a duplicate.
    Sending the SAME Message-ID on every attempt lets mail servers and clients recognise and drop
    that duplicate. An API-based provider with idempotency support should be given this key.
    """
    return f"outbox-{email.id}"


def deliver_pending(limit=20):
    """Lease and send pending emails over SMTP; expired claims can be retried."""
    config = current_app.config
    if not config.get("MAIL_SERVER"):
        return 0

    now = utcnow()
    claim_token = str(uuid4())
    claim_expiry = now + timedelta(seconds=config.get("MAIL_LEASE_SECONDS", 300))
    available = db.or_(
        OutboxEmail.claim_token.is_(None),
        OutboxEmail.claimed_until <= now,
    )
    candidates = (select(OutboxEmail.id)
                  .where(OutboxEmail.sent_at.is_(None), OutboxEmail.attempts < MAX_ATTEMPTS, available)
                  .order_by(OutboxEmail.id).limit(limit))
    db.session.execute(
        update(OutboxEmail)
        .where(
            OutboxEmail.id.in_(candidates),
            OutboxEmail.sent_at.is_(None),
            OutboxEmail.attempts < MAX_ATTEMPTS,
            available,
        )
        .values(
            claim_token=claim_token,
            claimed_until=claim_expiry,
            attempts=OutboxEmail.attempts + 1,
        )
    )
    db.session.commit()
    pending = (OutboxEmail.query.filter_by(claim_token=claim_token)
               .order_by(OutboxEmail.id).all())
    if not pending:
        return 0

    sent = 0

    def release(email_id, error):
        db.session.execute(
            update(OutboxEmail)
            .where(OutboxEmail.id == email_id, OutboxEmail.claim_token == claim_token)
            .values(claim_token=None, claimed_until=None, last_error=str(error)[:500])
        )
        db.session.commit()

    def renew(email_id):
        now = utcnow()
        result = db.session.execute(
            update(OutboxEmail)
            .where(
                OutboxEmail.id == email_id,
                OutboxEmail.claim_token == claim_token,
                OutboxEmail.claimed_until > now,
            )
            .values(claimed_until=now + timedelta(seconds=config.get("MAIL_LEASE_SECONDS", 300)))
        )
        db.session.commit()
        return result.rowcount == 1

    try:
        with smtplib.SMTP(config["MAIL_SERVER"], config.get("MAIL_PORT", 587), timeout=10) as smtp:
            if config.get("MAIL_USE_TLS", True):
                smtp.starttls()
            if config.get("MAIL_USERNAME"):
                smtp.login(config["MAIL_USERNAME"], config.get("MAIL_PASSWORD") or "")
            for email in pending:
                if not renew(email.id):
                    continue
                message = EmailMessage()
                message["From"], message["To"], message["Subject"] = config["MAIL_FROM"], email.to_address, email.subject
                message.set_content(email.body)
                domain = parseaddr(config["MAIL_FROM"])[1].rpartition("@")[2] or "inrole.local"
                message["Message-ID"] = f"<{idempotency_key(email)}@{domain}>"
                message["X-InRole-Outbox-Id"] = idempotency_key(email)
                try:
                    smtp.send_message(message)
                except smtplib.SMTPException as error:
                    release(email.id, error)
                    continue
                recorded = db.session.execute(
                    update(OutboxEmail)
                    .where(OutboxEmail.id == email.id, OutboxEmail.claim_token == claim_token)
                    .values(sent_at=utcnow(), last_error=None, claim_token=None, claimed_until=None)
                )
                db.session.commit()
                if recorded.rowcount == 1:      # 0 means our lease ran out and another worker owns it now
                    sent += 1
    except (OSError, smtplib.SMTPException) as error:      # server down: keep them pending for next time
        current_app.logger.warning("Email delivery failed: %s", error)
        for email in pending:
            release(email.id, error)
    return sent


@mail_bp.route("/admin/outbox")
@role_required("admin")
def outbox():
    emails = OutboxEmail.query.order_by(OutboxEmail.id.desc()).limit(100).all()
    return render_template("outbox.html", emails=emails, now=utcnow(),
                           max_attempts=MAX_ATTEMPTS, mail_server=current_app.config.get("MAIL_SERVER"))


def init_mail(app):
    @app.after_request
    def _send_after_request(response):
        if app.config.get("MAIL_SERVER") and not app.config.get("TESTING"):
            try:
                deliver_pending()
            except Exception:                                    # never break a page because of email
                db.session.rollback()
                app.logger.exception("Email delivery error")
        return response

    @app.cli.command("send-emails")
    def send_emails_command():
        """Send pending emails from the outbox now."""
        click.echo(f"Sent {deliver_pending(limit=500)} email(s).")

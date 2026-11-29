"""Protection against password guessing (issue: no protection against password guessing).

Every failed log-in is recorded with the email that was tried and the network address it came
from. Within a time window (LOGIN_LOCK_MINUTES):
  * after LOGIN_MAX_FAILURES failures for one email, that email is locked for the rest of the window;
  * after LOGIN_MAX_FAILURES_PER_IP failures from one address (any emails), that address is locked.
A successful log-in clears the failures for that email.

Design notes
  * Failures are counted for any email typed, registered or not, so the response never reveals
    whether an account exists.
  * While locked, the password is not even checked, so guessing during a lock gains nothing.
  * The lock is short and automatic: someone who deliberately locks another person out only
    delays them for a few minutes (a deliberate trade-off against permanent lockouts).
  * Records live in the database, so the limit survives a server restart.
"""
import math
from datetime import timedelta

from flask import current_app

from app import db
from app.timeutil import utcnow


class FailedLogin(db.Model):
    __tablename__ = "failed_login"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(150), nullable=False, index=True)
    ip = db.Column(db.String(64), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


def _window():
    return timedelta(minutes=current_app.config.get("LOGIN_LOCK_MINUTES", 15))


def minutes_locked(email, ip, now=None):
    """0 if this email/address may try to log in now, otherwise the whole minutes left to wait."""
    now = now or utcnow()
    since = now - _window()
    FailedLogin.query.filter(FailedLogin.created_at < since).delete()   # forget old failures
    db.session.commit()
    waits = []
    for column, value, limit in ((FailedLogin.email, email, current_app.config.get("LOGIN_MAX_FAILURES", 5)),
                                 (FailedLogin.ip, ip, current_app.config.get("LOGIN_MAX_FAILURES_PER_IP", 20))):
        recent = (FailedLogin.query.filter(column == value, FailedLogin.created_at >= since)
                  .order_by(FailedLogin.created_at.desc()).limit(limit).all())
        if len(recent) >= limit:
            unlock_at = recent[-1].created_at + _window()     # when the oldest of the last `limit` expires
            waits.append(max(1, math.ceil((unlock_at - now).total_seconds() / 60)))
    return max(waits, default=0)


def record_failure(email, ip):
    db.session.add(FailedLogin(email=email[:150], ip=(ip or "unknown")[:64]))
    db.session.commit()


def clear_failures(email):
    FailedLogin.query.filter_by(email=email).delete()
    db.session.commit()

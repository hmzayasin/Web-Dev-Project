"""Deadline handling for applications that are delayed in transit (F7 + R2).

The problem: an applicant clicks "Apply" a minute before the deadline, the connection
drops, and the request only reaches the server after the deadline. Checking only the
arrival time would reject them unfairly.

The fix: when the vacancy page is shown, the server gives the apply form a *signed*
token saying "this user opened the form for this vacancy at time T". If a request
arrives after the deadline, we accept it only when:
  * the token is genuine (signed with the app's secret key, so it can't be forged or edited),
  * it belongs to this user and this vacancy,
  * it was issued BEFORE the deadline (the applicant really started in time), and
  * the request arrives within GRACE of the deadline (so old pages can't be reused later).
A vacancy that was closed by the recruiter, hidden or removed is never reopened this way.

The browser's own clock is never trusted: every time comes from the server.
"""
from datetime import datetime, time, timedelta

from flask import current_app
from flask_login import current_user
from itsdangerous import BadSignature, URLSafeSerializer

from app.timeutil import local_now

GRACE = timedelta(minutes=15)
_SALT = "inrole-apply-intent"


def now():
    """Current time in the application timezone (APP_TIMEZONE). A function so tests can replace it."""
    return local_now()


def deadline_of(closing_date):
    """The closing date is inclusive: applications close at midnight at the END of that day (app timezone)."""
    return datetime.combine(closing_date + timedelta(days=1), time.min)


def _serializer():
    return URLSafeSerializer(current_app.secret_key, salt=_SALT)


def make_apply_token(vacancy_id, user_id, issued_at=None):
    issued_at = issued_at or now()
    # store the wall-clock time in the app timezone, so the server's own timezone never matters
    return _serializer().dumps({"v": vacancy_id, "u": user_id, "t": issued_at.isoformat()})


def read_apply_token(token):
    try:
        data = _serializer().loads(token or "")
    except BadSignature:
        return None
    return data if isinstance(data, dict) else None


def check_apply_window(vacancy, user_id, token, at=None):
    """Return (accepted, arrived_late)."""
    at = at or now()
    if vacancy.status != "open" or vacancy.employer.status != "verified":
        return False, False
    if vacancy.closing_date is None:
        return True, False
    deadline = deadline_of(vacancy.closing_date)
    if at < deadline:
        return True, False
    data = read_apply_token(token)
    if not data or data.get("v") != vacancy.id or data.get("u") != user_id:
        return False, False
    try:
        issued = datetime.fromisoformat(data["t"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, False
    if issued < deadline and at - deadline <= GRACE:
        return True, True
    return False, False


def init_apply_window(app):
    app.jinja_env.globals["apply_token"] = lambda vacancy_id: make_apply_token(vacancy_id, current_user.id)

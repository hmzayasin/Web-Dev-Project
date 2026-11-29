"""One place for dates and times (issue: times shown in UTC, deadlines in server time).

Rules used everywhere in InRole:
  * STORE times in UTC (naive datetimes in the database, as before) using utcnow().
  * SHOW times and DECIDE deadlines in one application timezone, APP_TIMEZONE in config.py
    (default Asia/Shanghai, override with the APP_TIMEZONE environment variable).
  * A closing date is a calendar date in that timezone; applications close at midnight at its end.

This module has no Flask imports so the business rules can use it and stay easy to test.
"""
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

DEFAULT_TIMEZONE = "Asia/Shanghai"
_tz = timezone.utc
_tz_name = "UTC"


def configure(name):
    """Set the application timezone. Returns False (and falls back to UTC) if the name is unknown.
    On Windows the timezone database comes from the 'tzdata' package in requirements.txt."""
    global _tz, _tz_name
    try:
        _tz, _tz_name = ZoneInfo(name), name
        return True
    except Exception:
        _tz, _tz_name = timezone.utc, "UTC"
        return False


def tz_name():
    return _tz_name


def utcnow():
    """Current time in UTC for storing in the database (replaces the deprecated datetime.utcnow())."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_now():
    """Current wall-clock time in the application timezone (naive)."""
    return datetime.now(_tz).replace(tzinfo=None)


def local_today():
    """Today's date in the application timezone: used for closing dates and deadlines."""
    return local_now().date()


def to_local(value):
    """A stored (naive UTC) datetime converted to the application timezone."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_tz)


def local_to_utc(value):
    """A naive wall-clock time typed in the application timezone -> naive UTC for storing."""
    return value.replace(tzinfo=_tz).astimezone(timezone.utc).replace(tzinfo=None)


def format_local(value, fmt="%d %b %Y"):
    """Jinja filter: {{ application.created_at|local('%d %b %Y, %H:%M') }}"""
    return "" if value is None else to_local(value).strftime(fmt)


configure(DEFAULT_TIMEZONE)

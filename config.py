import os
from pathlib import Path
BASE = Path(__file__).resolve().parent
class Config:
    DEMO_MODE = os.environ.get(
        "DEMO_MODE",
        "0" if os.environ.get("FLASK_ENV") == "production" or os.environ.get("APP_ENV") == "production" else "1",
    ).lower() in ("1", "true", "yes", "on")
    SECRET_KEY = os.environ.get("SECRET_KEY", "inrole-demo-change-this-key")
    SESSION_COOKIE_SAMESITE = os.environ.get("SESSION_COOKIE_SAMESITE", "Lax")
    SESSION_COOKIE_SECURE = os.environ.get(
        "SESSION_COOKIE_SECURE",
        "1" if os.environ.get("FLASK_ENV") == "production" or os.environ.get("APP_ENV") == "production" else "0",
    ).lower() in ("1", "true", "yes", "on")
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL", f"sqlite:///{BASE/'instance'/'inrole.db'}")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024
    # Private CV storage. In deployment this MUST be a persistent, backed-up volume outside the web root
    # (see "Deployment: private storage and backups" in the README).
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", str(BASE / "private_uploads"))
    CV_ORPHAN_GRACE_HOURS = 24        # unreferenced CV files younger than this are never removed
    # one timezone for showing times and deciding deadlines (see app/timeutil.py)
    APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Asia/Shanghai")
    JOBS_PER_PAGE = 9
    # log-in protection (app/login_guard.py)
    LOGIN_MAX_FAILURES = 5            # per email address
    LOGIN_MAX_FAILURES_PER_IP = 20    # per network address, across all emails
    LOGIN_LOCK_MINUTES = 15
    # staff invites (app/team.py) and CV retention (app/retention.py)
    INVITE_VALID_DAYS = 7
    CV_RETENTION_DAYS = 180           # CVs of finished applications are deleted after this many days
    # email (app/mailer.py). Without MAIL_SERVER, emails are only stored in the admin Outbox.
    MAIL_SERVER = os.environ.get("MAIL_SERVER")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "1") == "1"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD")
    MAIL_FROM = os.environ.get("MAIL_FROM", "InRole <no-reply@inrole.local>")
    MAIL_LEASE_SECONDS = int(os.environ.get("MAIL_LEASE_SECONDS", "300"))
    PASSWORD_RESET_MINUTES = 60
    PASSWORD_RESETS_PER_HOUR = 3
    # interview booking (app/interviews.py)
    INTERVIEW_CANCEL_HOURS = 2        # applicants can't cancel or move a booking closer than this to the start

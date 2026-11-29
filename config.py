import os
from pathlib import Path
BASE = Path(__file__).resolve().parent
class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "inrole-demo-change-this-key")
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL", f"sqlite:///{BASE/'instance'/'inrole.db'}")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024
    UPLOAD_FOLDER = str(BASE / "private_uploads")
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

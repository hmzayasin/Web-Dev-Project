"""F1 accounts: register, log in, log out (M).

Security notes
  * Every form here carries a CSRF token (checked app-wide in app/csrf.py).
  * Log out is POST-only, so another site can't log a user out with a link or image.
  * ?next= is only followed when it points back into InRole (no open redirects).
  * Public sign-up can only create applicants or recruiters; reviewers and admins are created by staff.
"""
from datetime import timedelta
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import db
from app.login_guard import clear_failures, minutes_locked, record_failure
from app.models import Employer, User

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

SIGNUP_ROLES = ("applicant", "recruiter")
LIMITS = {"name": 100, "email": 150, "organisation": 120, "organisation_description": 1000}


def _safe_next(target):
    """Only allow relative paths on this site, e.g. '/jobs/3'. Blocks '//evil.com' and 'https://evil.com'."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    parts = urlparse(target)
    return target if not parts.scheme and not parts.netloc else None


def _fresh_session_token():
    # a new CSRF token after a log-in/log-out so an old token can't be reused
    session.pop("_csrf_token", None)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        ip = request.remote_addr or "unknown"
        wait = minutes_locked(email, ip)                    # checked BEFORE the password (see login_guard.py)
        if wait:
            flash(f"Too many failed log-in attempts. Please wait {wait} minute{'s' if wait != 1 else ''} and try again.", "error")
            return render_template("login.html", email=email), 429
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(request.form.get("password", "")):
            clear_failures(email)
            login_user(user)
            _fresh_session_token()
            flash("Welcome back.", "success")
            return redirect(_safe_next(request.args.get("next")) or url_for("main.dashboard"))
        record_failure(email, ip)
        flash("Email or password was incorrect.", "error")
        return render_template("login.html", email=email), 401
    return render_template("login.html", email="")


MIN_PASSWORD = 8


def validate_person(form):
    """Name, email and password checks shared by sign-up and staff invites."""
    errors = []
    name, email = form.get("name", "").strip(), form.get("email", "").strip().lower()
    if not name or len(name) > LIMITS["name"]:
        errors.append("Enter your full name (up to 100 characters).")
    local, _, domain = email.partition("@")
    if not local or "." not in domain or " " in email or len(email) > LIMITS["email"]:
        errors.append("Enter a valid email address.")
    if len(form.get("password", "")) < MIN_PASSWORD:
        errors.append(f"Choose a password of at least {MIN_PASSWORD} characters.")
    return errors


def _validate_signup(form):
    errors = validate_person(form)
    email = form.get("email", "").strip().lower()
    role = form.get("role", "applicant")
    organisation = form.get("organisation", "").strip()
    if role not in SIGNUP_ROLES:
        errors.append("Choose whether you are joining as an applicant or a recruiter.")
    if role == "recruiter" and not (2 <= len(organisation) <= LIMITS["organisation"]):
        errors.append("Recruiters must enter their organisation's name.")
    if not errors and User.query.filter_by(email=email).first():
        errors.append("That email is already registered.")
    return errors


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        errors = _validate_signup(request.form)
        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("register.html", form=request.form), 400
        form = request.form
        role = form["role"]
        employer = None
        if role == "recruiter":
            # R6: new organisations start as "pending" until an admin verifies them in the moderation queue
            employer = Employer(name=form["organisation"].strip(), status="pending",
                                description=form.get("organisation_description", "").strip()[:LIMITS["organisation_description"]])
            db.session.add(employer)
            db.session.flush()
        user = User(name=form["name"].strip(), email=form["email"].strip().lower(), role=role,
                    employer_id=employer.id if employer else None)
        user.set_password(form["password"])
        db.session.add(user)
        db.session.commit()
        login_user(user)
        _fresh_session_token()
        if employer:
            flash("Account created. You can draft vacancies now; publishing starts once an admin verifies your organisation.", "success")
        else:
            flash("Account created. Add your CV on your profile before you apply.", "success")
        return redirect(url_for("main.dashboard"))
    return render_template("register.html", form={})


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    _fresh_session_token()
    flash("You have been logged out.", "success")
    return redirect(url_for("main.home"))


# ---------------- forgot password (reset by email) ----------------
# The link holds a token signed with the app's secret key that:
#   * expires after PASSWORD_RESET_MINUTES,
#   * contains part of the CURRENT password hash, so it stops working once the password changes
#     (each link works once, and old links die when the password is reset),
#   * can't be forged or edited to point at another account.
# The page always gives the same answer, so it never reveals whether an email is registered.
_RESET_SALT = "inrole-password-reset"


def _reset_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt=_RESET_SALT)


def make_reset_token(user):
    return _reset_serializer().dumps({"u": user.id, "h": user.password_hash[-16:]})


def user_from_reset_token(token):
    max_age = current_app.config.get("PASSWORD_RESET_MINUTES", 60) * 60
    try:
        data = _reset_serializer().loads(token, max_age=max_age)
        user = db.session.get(User, int(data["u"]))
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None
    if user is None or user.password_hash[-16:] != data.get("h"):
        return None
    return user


@auth_bp.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for("account.settings"))
    if request.method == "POST":
        from app.mailer import OutboxEmail, queue_email
        from app.timeutil import utcnow
        email = request.form.get("email", "").strip().lower()
        user = User.query.filter_by(email=email).first()
        recent = OutboxEmail.query.filter(OutboxEmail.to_address == email, OutboxEmail.kind == "password-reset",
                                          OutboxEmail.created_at >= utcnow() - timedelta(hours=1)).count()
        if user and recent < current_app.config.get("PASSWORD_RESETS_PER_HOUR", 3):
            link = url_for("auth.reset_password", token=make_reset_token(user), _external=True)
            minutes = current_app.config.get("PASSWORD_RESET_MINUTES", 60)
            queue_email(user.email, "Reset your InRole password",
                        f"Hi {user.name},\n\nSomeone asked to reset the password for this InRole account. "
                        f"If it was you, open this link within {minutes} minutes:\n\n{link}\n\n"
                        "If it wasn't you, ignore this email: your password stays the same.",
                        kind="password-reset")
            db.session.commit()
        flash("If that email belongs to an InRole account, we've sent a link to reset the password. "
              "Check your inbox.", "success")
        return redirect(url_for("auth.login"))
    return render_template("forgot.html")


@auth_bp.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = user_from_reset_token(token)
    if user is None:
        return render_template("reset.html", valid=False), 410
    if request.method == "POST":
        new, confirm = request.form.get("password", ""), request.form.get("confirm_password", "")
        if len(new) < MIN_PASSWORD:
            flash(f"Choose a password of at least {MIN_PASSWORD} characters.", "error")
        elif new != confirm:
            flash("The passwords don't match.", "error")
        else:
            user.set_password(new)                     # this also invalidates the link
            clear_failures(user.email)
            db.session.commit()
            flash("Your password has been reset. You can log in now.", "success")
            return redirect(url_for("auth.login"))
        return render_template("reset.html", valid=True), 400
    return render_template("reset.html", valid=True)

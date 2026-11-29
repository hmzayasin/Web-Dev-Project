"""Account self-service (issue: account self-service and CV data retention).

Every user can change their name and password. Applicants can delete their account:
  * active applications are withdrawn (with a status event, so employers see what happened),
  * their profile CV and every CV they sent are deleted from storage,
  * saved jobs and failed log-in records are removed,
  * the user record is anonymised rather than deleted, so employers' application history (R5)
    stays consistent without holding personal data.
Staff accounts belong to an employer, so they are removed by a recruiter (Team page) or an admin.
"""
import secrets

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, logout_user

from app import db
from app.application_rules import is_withdrawable
from app.auth import LIMITS, MIN_PASSWORD, _fresh_session_token
from app.cv_files import remove_cv
from app.login_guard import FailedLogin
from app.models import Application, StatusEvent
from app.timeutil import utcnow

account_bp = Blueprint("account", __name__, url_prefix="/account")


@account_bp.route("/")
@login_required
def settings():
    return render_template("account.html")


@account_bp.route("/name", methods=["POST"])
@login_required
def change_name():
    name = request.form.get("name", "").strip()
    if not name or len(name) > LIMITS["name"]:
        flash("Enter your full name (up to 100 characters).", "error")
    else:
        current_user.name = name
        db.session.commit()
        flash("Your name has been updated.", "success")
    return redirect(url_for("account.settings"))


@account_bp.route("/password", methods=["POST"])
@login_required
def change_password():
    current = request.form.get("current_password", "")
    new = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")
    if not current_user.check_password(current):
        flash("Your current password was incorrect.", "error")
    elif len(new) < MIN_PASSWORD:
        flash(f"Choose a new password of at least {MIN_PASSWORD} characters.", "error")
    elif new != confirm:
        flash("The new passwords don't match.", "error")
    elif new == current:
        flash("Choose a password different from your current one.", "error")
    else:
        current_user.set_password(new)
        db.session.commit()
        _fresh_session_token()
        flash("Your password has been changed.", "success")
    return redirect(url_for("account.settings"))


@account_bp.route("/delete", methods=["POST"])
@login_required
def delete_account():
    if current_user.role != "applicant":
        flash("Staff and admin accounts are removed by a recruiter or an administrator.", "error")
        return redirect(url_for("account.settings"))
    if not current_user.check_password(request.form.get("password", "")):
        flash("Your password was incorrect, so your account was not deleted.", "error")
        return redirect(url_for("account.settings"))
    if request.form.get("confirm", "").strip().upper() != "DELETE":
        flash("Type DELETE to confirm.", "error")
        return redirect(url_for("account.settings"))

    user, now = current_user._get_current_object(), utcnow()
    files = [user.cv_filename]
    for application in Application.query.filter_by(applicant_id=user.id).all():
        if is_withdrawable(application.status):
            db.session.add(StatusEvent(application_id=application.id, from_status=application.status,
                                       to_status="Withdrawn", note="The applicant deleted their account.",
                                       created_by_id=user.id))
            application.status = "Withdrawn"
        files.append(application.cv_filename)
        application.cv_filename = None
        application.cv_removed_at = now
    from app.saved import SavedVacancy
    SavedVacancy.query.filter_by(user_id=user.id).delete()
    FailedLogin.query.filter_by(email=user.email).delete()
    user.name = "Deleted applicant"
    user.email = f"deleted-{user.id}@deleted.inrole"
    user.cv_filename = None
    user.set_password(secrets.token_urlsafe(32))      # nobody knows it, so the account can't be used again
    db.session.commit()
    for filename in files:
        remove_cv(filename)
    logout_user()
    _fresh_session_token()
    flash("Your account and CVs have been deleted.", "success")
    return redirect(url_for("main.home"))

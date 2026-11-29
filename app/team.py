"""Employer teams: recruiters invite colleagues (issue: employers cannot add more staff members).

The brief says employers may involve several members of staff. Public sign-up always creates a
NEW organisation, so colleagues join an existing employer through an invite instead:

  1. A recruiter creates an invite for a role (recruiter or reviewer), optionally for one email.
  2. InRole shows a link containing a token signed with the app's secret key (it can't be forged
     or pointed at another employer). The recruiter sends it to their colleague themselves.
  3. The colleague opens the link, creates their account, and is linked to the SAME employer.

Each invite is single use, expires after INVITE_VALID_DAYS and can be revoked. Admin and
applicant accounts can never be created this way, and a suspended employer can't invite anyone.
"""
from datetime import timedelta

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_user
from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import update

from app import db
from app.auth import _fresh_session_token, validate_person
from app.mailer import queue_email
from app.main import role_required
from app.models import Employer, User
from app.timeutil import utcnow

INVITE_ROLES = ("recruiter", "reviewer")
_SALT = "inrole-staff-invite"


class StaffInvite(db.Model):
    __tablename__ = "staff_invite"
    id = db.Column(db.Integer, primary_key=True)
    employer_id = db.Column(db.Integer, db.ForeignKey("employer.id"), nullable=False, index=True)
    role = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(150))                  # optional: only this email may use the invite
    created_by_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)
    used_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    revoked_at = db.Column(db.DateTime)
    employer = db.relationship("Employer")
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    @property
    def state(self):
        if self.used_at:
            return "used"
        if self.revoked_at:
            return "revoked"
        if self.expires_at <= utcnow():
            return "expired"
        return "pending"


team_bp = Blueprint("team", __name__)


def _serializer():
    return URLSafeSerializer(current_app.secret_key, salt=_SALT)


def invite_link(invite):
    return url_for("team.join", token=_serializer().dumps({"i": invite.id}), _external=True)


def _invite_from_token(token):
    """Return (invite, None) for a usable invite, or (None, message)."""
    try:
        data = _serializer().loads(token)
        invite = db.session.get(StaffInvite, int(data["i"]))
    except (BadSignature, KeyError, TypeError, ValueError):
        invite = None
    if invite is None:
        return None, "This invite link isn't valid. Ask your colleague for a new one."
    messages = {"used": "This invite has already been used.", "revoked": "This invite was cancelled.",
                "expired": "This invite has expired. Ask your colleague for a new one."}
    if invite.state != "pending":
        return None, messages[invite.state]
    if invite.employer.status == "suspended":
        return None, "This organisation can't add staff at the moment."
    return invite, None


def _my_employer():
    """The recruiter's own employer (recruiters who were removed from one get 403)."""
    if current_user.employer_id is None:
        abort(403)
    return current_user.employer


@team_bp.route("/team")
@role_required("recruiter")
def team():
    employer = _my_employer()
    members = User.query.filter_by(employer_id=employer.id).order_by(User.role, User.name).all()
    invites = (StaffInvite.query.filter_by(employer_id=employer.id)
               .order_by(StaffInvite.created_at.desc()).limit(20).all())
    links = {i.id: invite_link(i) for i in invites if i.state == "pending"}
    return render_template("team.html", employer=employer, members=members, invites=invites, links=links,
                           roles=INVITE_ROLES, valid_days=current_app.config.get("INVITE_VALID_DAYS", 7))


@team_bp.route("/team/invites", methods=["POST"])
@role_required("recruiter")
def create_invite():
    employer = _my_employer()
    if employer.status == "suspended":
        flash("Your organisation is suspended, so it can't add staff.", "error")
        return redirect(url_for("team.team"))
    role = request.form.get("role", "")
    email = request.form.get("email", "").strip().lower()
    if role not in INVITE_ROLES:
        flash("Choose whether the colleague is a recruiter or a reviewer.", "error")
        return redirect(url_for("team.team"))
    if email:
        local, _, domain = email.partition("@")
        if not local or "." not in domain or " " in email or len(email) > 150:
            flash("Enter a valid email address, or leave it blank.", "error")
            return redirect(url_for("team.team"))
        if User.query.filter_by(email=email).first():
            flash("Someone with that email already has an InRole account.", "error")
            return redirect(url_for("team.team"))
    days = current_app.config.get("INVITE_VALID_DAYS", 7)
    invite = StaffInvite(employer_id=employer.id, role=role, email=email or None,
                         created_by_id=current_user.id, expires_at=utcnow() + timedelta(days=days))
    db.session.add(invite)
    db.session.flush()
    if email:                                     # F21: also email the link when we know the address
        queue_email(email, f"{current_user.name} invited you to {employer.name} on InRole",
                    f"Hi,\n\n{current_user.name} invited you to join {employer.name} on InRole as a {role}.\n\n"
                    f"Create your account here (the link works once and expires in {days} days):\n{invite_link(invite)}",
                    kind="invite")
    db.session.commit()
    flash(f"Invite created{' and emailed' if email else ''}. You can also copy the link below. "
          f"It works once and expires in {days} days.", "success")
    return redirect(url_for("team.team"))


@team_bp.route("/team/invites/<int:iid>/revoke", methods=["POST"])
@role_required("recruiter")
def revoke_invite(iid):
    employer = _my_employer()
    invite = db.get_or_404(StaffInvite, iid)
    if invite.employer_id != employer.id:
        abort(403)
    if invite.state == "pending":
        invite.revoked_at = utcnow()
        db.session.commit()
        flash("Invite cancelled. The link no longer works.", "success")
    return redirect(url_for("team.team"))


@team_bp.route("/team/members/<int:uid>/remove", methods=["POST"])
@role_required("recruiter")
def remove_member(uid):
    employer = _my_employer()
    member = db.get_or_404(User, uid)
    if member.employer_id != employer.id:
        abort(403)
    if member.id == current_user.id:
        flash("You can't remove yourself. Ask another recruiter in your organisation.", "error")
        return redirect(url_for("team.team"))
    member.employer_id = None      # they keep their login but lose access to this employer's data
    db.session.commit()
    flash(f"{member.name} no longer has access to {employer.name}.", "success")
    return redirect(url_for("team.team"))


@team_bp.route("/join/<token>", methods=["GET", "POST"])
def join(token):
    if current_user.is_authenticated:
        flash("Log out first to accept an invite with a new account.", "error")
        return redirect(url_for("main.dashboard"))
    invite, error = _invite_from_token(token)
    if error:
        return render_template("join.html", invite=None, error=error, form={}), 410
    if request.method == "POST":
        form = request.form
        email = form.get("email", "").strip().lower()
        errors = validate_person(form)
        if invite.email and email != invite.email:
            errors.append("This invite is for a different email address.")
        if not errors and User.query.filter_by(email=email).first():
            errors.append("That email is already registered.")
        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("join.html", invite=invite, error=None, form=form), 400
        user = User(name=form["name"].strip(), email=email, role=invite.role, employer_id=invite.employer_id)
        user.set_password(form["password"])
        db.session.add(user)
        db.session.flush()
        # claim the invite atomically, so two people can't use the same link at the same moment
        claimed = db.session.execute(
            update(StaffInvite).where(StaffInvite.id == invite.id, StaffInvite.used_at.is_(None),
                                      StaffInvite.revoked_at.is_(None))
            .values(used_at=utcnow(), used_by_id=user.id)).rowcount
        if claimed != 1:
            db.session.rollback()
            return render_template("join.html", invite=None, error="This invite has already been used.", form={}), 410
        db.session.commit()
        login_user(user)
        _fresh_session_token()
        flash(f"Welcome to {invite.employer.name} on InRole.", "success")
        return redirect(url_for("main.dashboard"))
    return render_template("join.html", invite=invite, error=None, form={"email": invite.email or ""})

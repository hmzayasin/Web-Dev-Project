"""Tests for Mahad's issues: staff invites, log-in limits, account self-service and CV retention."""
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest

from app import db
from app.login_guard import FailedLogin
from app.models import Application, Employer, StatusEvent, User, Vacancy
from app.retention import purge_expired_cvs
from app.saved import SavedVacancy
from app.team import StaffInvite, invite_link
from app.timeutil import utcnow

from .conftest import csrf, login, logout, post

PASSWORD = "InRole123!"


def user_id(app, email):
    with app.app_context():
        return User.query.filter_by(email=email).one().id


def logged_in(client):
    with client.session_transaction() as session:
        return session.get("_user_id")


# =============================== staff invites ===============================
def make_invite(app, client, role="reviewer", email=""):
    login(client, "recruiter@inrole.demo")
    post(client, "/team/invites", {"role": role, "email": email})
    logout(client)
    with app.app_context():
        invite = StaffInvite.query.order_by(StaffInvite.id.desc()).first()
        with app.test_request_context():
            return invite.id, invite_link(invite).split("/join/")[1]


def join(client, token, **over):
    data = {"name": "Nora Quinn", "email": "nora@northstar.ie", "password": "longenough1"}
    data.update(over)
    return post(client, f"/join/{token}", data)


def test_recruiter_sees_team_page_and_others_dont(client):
    login(client, "recruiter@inrole.demo")
    html = client.get("/team").get_data(as_text=True)
    assert "Northstar Technologies" in html and "reviewer@inrole.demo" in html
    for email in ("reviewer@inrole.demo", "applicant@inrole.demo", "admin@inrole.demo"):
        logout(client)
        login(client, email)
        assert client.get("/team").status_code == 403, email


def test_invited_reviewer_joins_the_same_employer(app, client):
    _, token = make_invite(app, client, "reviewer")
    assert "Join Northstar Technologies" in client.get(f"/join/{token}").get_data(as_text=True)
    response = join(client, token)
    assert response.status_code == 302 and logged_in(client)
    with app.app_context():
        nora = User.query.filter_by(email="nora@northstar.ie").one()
        northstar = Employer.query.filter_by(name="Northstar Technologies").one()
        assert nora.role == "reviewer" and nora.employer_id == northstar.id
    # the new reviewer can see Northstar's applicants straight away
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Graduate Software Developer").one().id
    assert client.get(f"/manage/vacancies/{vid}/applicants").status_code == 200


def test_invite_works_only_once(app, client):
    _, token = make_invite(app, client)
    join(client, token)
    logout(client)
    assert join(client, token, email="second@northstar.ie").status_code == 410
    with app.app_context():
        assert User.query.filter_by(email="second@northstar.ie").first() is None


def test_expired_and_revoked_invites_are_refused(app, client):
    iid, token = make_invite(app, client)
    with app.app_context():
        db.session.get(StaffInvite, iid).expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    assert client.get(f"/join/{token}").status_code == 410
    iid2, token2 = make_invite(app, client)
    login(client, "recruiter@inrole.demo")
    post(client, f"/team/invites/{iid2}/revoke")
    logout(client)
    assert join(client, token2).status_code == 410


def test_forged_or_edited_token_is_refused(client):
    assert client.get("/join/not-a-real-token").status_code == 410
    assert client.get("/join/eyJpIjoxfQ.forgedsignature").status_code == 410


def test_invite_for_an_email_only_works_for_that_email(app, client):
    _, token = make_invite(app, client, email="named@northstar.ie")
    assert join(client, token, email="someone.else@x.ie").status_code == 400
    assert join(client, token, email="named@northstar.ie").status_code == 302


def test_invites_can_only_be_recruiter_or_reviewer(app, client):
    login(client, "recruiter@inrole.demo")
    post(client, "/team/invites", {"role": "admin"})
    post(client, "/team/invites", {"role": "applicant"})
    with app.app_context():
        assert StaffInvite.query.count() == 0


def test_suspended_employer_cannot_invite(app, client):
    with app.app_context():
        Employer.query.filter_by(name="Northstar Technologies").one().status = "suspended"
        db.session.commit()
    login(client, "recruiter@inrole.demo")
    post(client, "/team/invites", {"role": "reviewer"})
    with app.app_context():
        assert StaffInvite.query.count() == 0


def test_recruiter_cannot_manage_another_employers_invites_or_members(app, client):
    iid, _ = make_invite(app, client)
    login(client, "pending.recruiter@inrole.demo")
    assert post(client, f"/team/invites/{iid}/revoke").status_code == 403
    assert post(client, f"/team/members/{user_id(app, 'reviewer@inrole.demo')}/remove").status_code == 403


def test_removing_a_member_takes_away_access(app, client):
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Graduate Software Developer").one().id
    login(client, "recruiter@inrole.demo")
    post(client, f"/team/members/{user_id(app, 'reviewer@inrole.demo')}/remove")
    logout(client)
    login(client, "reviewer@inrole.demo")
    assert client.get(f"/manage/vacancies/{vid}/applicants").status_code == 403


def test_recruiter_cannot_remove_themselves(app, client):
    login(client, "recruiter@inrole.demo")
    post(client, f"/team/members/{user_id(app, 'recruiter@inrole.demo')}/remove")
    with app.app_context():
        assert User.query.filter_by(email="recruiter@inrole.demo").one().employer_id is not None


def test_logged_in_user_cannot_use_an_invite(app, client):
    _, token = make_invite(app, client)
    login(client, "applicant@inrole.demo")
    assert client.get(f"/join/{token}").status_code == 302


# =============================== log-in limits ===============================
def bad_login(client, email="applicant@inrole.demo"):
    return post(client, "/auth/login", {"email": email, "password": "wrong-password"})


def test_email_is_locked_after_five_failures_even_with_the_right_password(app, client):
    for _ in range(5):
        assert bad_login(client).status_code == 401
    response = post(client, "/auth/login", {"email": "applicant@inrole.demo", "password": PASSWORD})
    assert response.status_code == 429 and "Too many failed log-in attempts" in response.get_data(as_text=True)
    assert logged_in(client) is None


def test_lock_ends_after_the_window(app, client):
    for _ in range(5):
        bad_login(client)
    with app.app_context():
        for failure in FailedLogin.query.all():
            failure.created_at -= timedelta(minutes=16)
        db.session.commit()
    login(client, "applicant@inrole.demo")
    assert logged_in(client) is not None


def test_success_clears_earlier_failures(app, client):
    for _ in range(4):
        bad_login(client)
    login(client, "applicant@inrole.demo")
    logout(client)
    with app.app_context():
        assert FailedLogin.query.filter_by(email="applicant@inrole.demo").count() == 0


def test_unknown_emails_are_limited_too_so_nothing_is_revealed(client):
    for _ in range(5):
        assert bad_login(client, "nobody@nowhere.ie").status_code == 401
    assert bad_login(client, "nobody@nowhere.ie").status_code == 429


def test_one_address_trying_many_emails_is_limited(app, client):
    app.config["LOGIN_MAX_FAILURES_PER_IP"] = 6
    for n in range(6):
        bad_login(client, f"guess{n}@x.ie")
    assert post(client, "/auth/login", {"email": "applicant@inrole.demo", "password": PASSWORD}).status_code == 429


# =============================== account self-service ===============================
def test_change_name(app, client):
    login(client, "reviewer@inrole.demo")
    post(client, "/account/name", {"name": "Rita Reviewer"})
    with app.app_context():
        assert User.query.filter_by(email="reviewer@inrole.demo").one().name == "Rita Reviewer"


@pytest.mark.parametrize("data", [
    {"current_password": "wrong", "new_password": "brandnew123", "confirm_password": "brandnew123"},
    {"current_password": PASSWORD, "new_password": "short", "confirm_password": "short"},
    {"current_password": PASSWORD, "new_password": "brandnew123", "confirm_password": "different123"},
    {"current_password": PASSWORD, "new_password": PASSWORD, "confirm_password": PASSWORD},
])
def test_bad_password_changes_are_refused(app, client, data):
    login(client, "applicant@inrole.demo")
    post(client, "/account/password", data)
    with app.app_context():
        assert User.query.filter_by(email="applicant@inrole.demo").one().check_password(PASSWORD)


def test_change_password(app, client):
    login(client, "applicant@inrole.demo")
    post(client, "/account/password", {"current_password": PASSWORD, "new_password": "brandnew123",
                                       "confirm_password": "brandnew123"})
    logout(client)
    assert post(client, "/auth/login", {"email": "applicant@inrole.demo", "password": PASSWORD}).status_code == 401
    login(client, "applicant@inrole.demo", "brandnew123")
    assert logged_in(client) is not None


def give_cvs(app):
    """Profile CV + a CV copy on the demo applicant's seeded application. Returns the file paths."""
    folder = Path(app.config["UPLOAD_FOLDER"])
    with app.app_context():
        user = User.query.filter_by(email="applicant@inrole.demo").one()
        user.cv_filename = "user_profile.pdf"
        application = Application.query.filter_by(applicant_id=user.id).first()
        application.cv_filename = "app_copy.pdf"
        db.session.commit()
    (folder / "user_profile.pdf").write_bytes(b"%PDF-1.4 profile")
    (folder / "app_copy.pdf").write_bytes(b"%PDF-1.4 sent")
    return folder / "user_profile.pdf", folder / "app_copy.pdf"


def test_applicant_can_delete_their_account(app, client):
    profile_cv, sent_cv = give_cvs(app)
    uid = user_id(app, "applicant@inrole.demo")
    login(client, "applicant@inrole.demo")
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Junior Data Analyst").one().id
    post(client, f"/saved/{vid}", {"action": "save"})
    response = post(client, "/account/delete", {"password": PASSWORD, "confirm": "DELETE"})
    assert response.status_code == 302 and logged_in(client) is None
    assert not profile_cv.exists() and not sent_cv.exists()
    with app.app_context():
        user = db.session.get(User, uid)
        assert user.name == "Deleted applicant" and "applicant@inrole.demo" != user.email and user.cv_filename is None
        application = Application.query.filter_by(applicant_id=uid).first()
        assert application.status == "Withdrawn" and application.cv_file is None
        assert StatusEvent.query.filter_by(application_id=application.id, to_status="Withdrawn").count() == 1
        assert SavedVacancy.query.filter_by(user_id=uid).count() == 0
    assert post(client, "/auth/login", {"email": "applicant@inrole.demo", "password": PASSWORD}).status_code == 401


@pytest.mark.parametrize("data", [{"password": "wrong", "confirm": "DELETE"}, {"password": PASSWORD, "confirm": "yes"}])
def test_delete_needs_password_and_confirmation(app, client, data):
    login(client, "applicant@inrole.demo")
    post(client, "/account/delete", data)
    with app.app_context():
        assert User.query.filter_by(email="applicant@inrole.demo").one() is not None


def test_staff_cannot_delete_their_account_here(app, client):
    login(client, "recruiter@inrole.demo")
    post(client, "/account/delete", {"password": PASSWORD, "confirm": "DELETE"})
    with app.app_context():
        assert User.query.filter_by(email="recruiter@inrole.demo").one().name == "Demo Recruiter"


def test_account_page_needs_login(client):
    assert client.get("/account/").status_code == 302


# =============================== CV retention ===============================
def finished_application(app, status, days_ago):
    folder = Path(app.config["UPLOAD_FOLDER"])
    with app.app_context():
        application = Application.query.filter_by(status=status).first()
        application.cv_filename = f"app_retention_{application.id}.pdf"
        (folder / application.cv_filename).write_bytes(b"%PDF-1.4 old")
        for event in StatusEvent.query.filter_by(application_id=application.id).all():
            db.session.delete(event)
        application.created_at = utcnow() - timedelta(days=days_ago)
        db.session.commit()
        return application.id, folder / application.cv_filename


def test_old_finished_application_cvs_are_deleted(app):
    aid, path = finished_application(app, "Rejected", days_ago=200)
    with app.app_context():
        assert purge_expired_cvs() >= 1
        application = db.session.get(Application, aid)
        assert application.cv_file is None and application.cv_removed_at is not None
    assert not path.exists()


def test_recent_or_active_applications_keep_their_cv(app):
    aid, path = finished_application(app, "Withdrawn", days_ago=10)
    with app.app_context():
        purge_expired_cvs()
        assert db.session.get(Application, aid).cv_file is not None
        active = Application.query.filter_by(status="Shortlisted").first()
        active.created_at = utcnow() - timedelta(days=400)
        db.session.commit()
        purge_expired_cvs()
        assert active.cv_removed_at is None
    assert path.exists()


def test_removed_cv_is_404_for_employers(app, client):
    aid, _ = finished_application(app, "Rejected", days_ago=200)
    with app.app_context():
        purge_expired_cvs()
    login(client, "recruiter@inrole.demo")
    assert client.get(f"/applications/{aid}/cv").status_code == 404

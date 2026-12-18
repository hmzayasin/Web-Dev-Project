"""Delayed applications at the deadline (R2 grace) and a different CV per application (R8)."""
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest

from app import apply_window, db
from app.apply_window import GRACE, check_apply_window, deadline_of, make_apply_token
from app.models import Application, User, Vacancy

from .conftest import csrf, docx_file, login, logout, pdf_file, post

APPLICANT = "applicant@inrole.demo"


def ids(app, title, email=APPLICANT):
    with app.app_context():
        return (Vacancy.query.filter_by(title=title).one().id,
                User.query.filter_by(email=email).one().id)


def give_profile_cv(app, content=b"PROFILE CV", email=APPLICANT):
    with app.app_context():
        user = User.query.filter_by(email=email).one()
        user.cv_filename = f"user_{user.id}_profile.pdf"
        (Path(app.config["UPLOAD_FOLDER"]) / user.cv_filename).write_bytes(content)
        db.session.commit()


def apply(client, vid, **data):
    data.setdefault("csrf_token", csrf(client))
    return client.post(f"/jobs/{vid}/apply", data=data, content_type="multipart/form-data")


def application_for(app, vid, email=APPLICANT):
    with app.app_context():
        user = User.query.filter_by(email=email).one()
        return Application.query.filter_by(vacancy_id=vid, applicant_id=user.id).first()


def cv_bytes(client, aid):
    response = client.get(f"/applications/{aid}/cv")
    assert response.status_code == 200
    return response.data


# ======================= 1. delayed requests at the deadline =======================
class FakeVacancy:
    def __init__(self, closing, status="open", employer_status="verified", vid=7):
        self.id, self.status, self.closing_date = vid, status, closing
        self.employer = type("E", (), {"status": employer_status})()


CLOSING = date(2026, 12, 1)
DEADLINE = deadline_of(CLOSING)            # midnight at the end of 1 Dec


def token(app, issued, vid=7, uid=3):
    with app.app_context():
        return make_apply_token(vid, uid, issued_at=issued)


def check(app, tok, at, **kw):
    with app.app_context():
        return check_apply_window(FakeVacancy(CLOSING, **kw), 3, tok, at=at)


def test_closing_day_is_inclusive():
    assert DEADLINE == datetime(2026, 12, 2, 0, 0)


def test_before_deadline_is_accepted_without_a_token(app):
    assert check(app, None, DEADLINE - timedelta(seconds=1)) == (True, False)


def test_started_in_time_and_delayed_a_few_minutes_is_accepted(app):
    tok = token(app, DEADLINE - timedelta(minutes=1))
    assert check(app, tok, DEADLINE + timedelta(minutes=5)) == (True, True)


def test_arriving_after_the_grace_period_is_rejected(app):
    tok = token(app, DEADLINE - timedelta(minutes=1))
    assert check(app, tok, DEADLINE + GRACE + timedelta(seconds=1)) == (False, False)


def test_form_opened_after_the_deadline_is_rejected(app):
    tok = token(app, DEADLINE + timedelta(minutes=1))
    assert check(app, tok, DEADLINE + timedelta(minutes=2)) == (False, False)


@pytest.mark.parametrize("bad", [None, "", "not-a-token", "eyJ2Ijo3fQ.forged"])
def test_missing_or_forged_token_is_rejected_after_deadline(app, bad):
    assert check(app, bad, DEADLINE + timedelta(minutes=1)) == (False, False)


def test_token_for_another_user_or_vacancy_is_rejected(app):
    at = DEADLINE + timedelta(minutes=1)
    issued = DEADLINE - timedelta(minutes=1)
    assert check(app, token(app, issued, uid=99), at) == (False, False)
    assert check(app, token(app, issued, vid=99), at) == (False, False)


@pytest.mark.parametrize("kw", [{"status": "closed"}, {"status": "removed"}, {"status": "hidden"},
                                {"employer_status": "suspended"}])
def test_grace_never_reopens_a_closed_removed_or_suspended_vacancy(app, kw):
    tok = token(app, DEADLINE - timedelta(minutes=1))
    assert check(app, tok, DEADLINE + timedelta(minutes=1), **kw) == (False, False)
    assert check(app, None, DEADLINE - timedelta(days=1), **kw) == (False, False)


def test_vacancy_without_closing_date_is_always_open(app):
    with app.app_context():
        assert check_apply_window(FakeVacancy(None), 3, None) == (True, False)


def test_apply_route_accepts_delayed_request_within_grace(app, client, monkeypatch):
    vid, uid = ids(app, "Junior Data Analyst")
    give_profile_cv(app)
    yesterday = date.today() - timedelta(days=1)
    with app.app_context():
        db.session.get(Vacancy, vid).closing_date = yesterday      # deadline was midnight last night
        db.session.commit()
    deadline = deadline_of(yesterday)
    tok = token(app, deadline - timedelta(minutes=1), vid=vid, uid=uid)   # page opened at 23:59
    login(client, APPLICANT)

    monkeypatch.setattr(apply_window, "now", lambda: deadline + timedelta(minutes=4))
    response = apply(client, vid, apply_token=tok)
    assert response.status_code == 302 and response.headers["Location"].endswith("/dashboard")
    with app.app_context():
        user = User.query.filter_by(email=APPLICANT).one()
        application = Application.query.filter_by(vacancy_id=vid, applicant_id=user.id).one()
        assert "grace period" in application.status_events[0].note


def test_apply_route_rejects_delayed_request_after_grace(app, client, monkeypatch):
    vid, uid = ids(app, "Junior Data Analyst")
    give_profile_cv(app)
    yesterday = date.today() - timedelta(days=1)
    with app.app_context():
        db.session.get(Vacancy, vid).closing_date = yesterday
        db.session.commit()
    deadline = deadline_of(yesterday)
    tok = token(app, deadline - timedelta(minutes=1), vid=vid, uid=uid)
    login(client, APPLICANT)
    monkeypatch.setattr(apply_window, "now", lambda: deadline + timedelta(hours=2))
    apply(client, vid, apply_token=tok)
    assert application_for(app, vid) is None


def test_detail_page_gives_apply_form_a_token(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    login(client, APPLICANT)
    assert 'name="apply_token"' in client.get(f"/jobs/{vid}").get_data(as_text=True)


# ======================= 2. a different CV for each application =======================
def test_profile_cv_is_copied_so_later_changes_do_not_affect_the_application(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app, b"ORIGINAL CV")
    login(client, APPLICANT)
    apply(client, vid, cv_choice="profile")
    application = application_for(app, vid)
    assert application.cv_filename and application.cv_filename.startswith("app_")
    # the applicant uploads a new profile CV afterwards
    post(client, "/profile", {"cv": (BytesIO(pdf_file(b"NEW PROFILE CV")), "new.pdf")}, content_type="multipart/form-data")
    assert cv_bytes(client, application.id) == b"ORIGINAL CV"      # employer still gets what was sent


def test_applicant_can_send_a_different_cv_to_each_job(app, client):
    analyst, _ = ids(app, "Junior Data Analyst")
    backend, _ = ids(app, "Backend Engineer (Python)")
    give_profile_cv(app, b"GENERAL CV")
    login(client, APPLICANT)
    apply(client, analyst, cv_choice="upload", cv=(BytesIO(pdf_file(b"DATA CV")), "data.pdf"))
    apply(client, backend, cv_choice="profile")
    first, second = application_for(app, analyst), application_for(app, backend)
    assert cv_bytes(client, first.id) == pdf_file(b"DATA CV")
    assert cv_bytes(client, second.id) == b"GENERAL CV"
    with app.app_context():                                          # the profile CV is untouched
        user = User.query.filter_by(email=APPLICANT).one()
        assert (Path(app.config["UPLOAD_FOLDER"]) / user.cv_filename).read_bytes() == b"GENERAL CV"


def test_can_apply_with_an_uploaded_cv_and_no_profile_cv(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    login(client, APPLICANT)
    apply(client, vid, cv_choice="upload", cv=(BytesIO(docx_file(b"ONLY CV")), "cv.docx"))
    application = application_for(app, vid)
    assert application.cv_filename.endswith(".docx")
    assert cv_bytes(client, application.id) == docx_file(b"ONLY CV")


def test_choosing_a_file_without_a_choice_uses_the_upload(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app, b"PROFILE")
    login(client, APPLICANT)
    apply(client, vid, cv=(BytesIO(pdf_file(b"TAILORED")), "t.pdf"))
    assert cv_bytes(client, application_for(app, vid).id) == pdf_file(b"TAILORED")


@pytest.mark.parametrize("data", [
    {"cv_choice": "upload"},                                              # no file chosen
    {"cv_choice": "upload", "cv": (BytesIO(b"MZ"), "virus.exe")},          # wrong type
])
def test_bad_upload_does_not_create_an_application(app, client, data):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app)
    login(client, APPLICANT)
    response = apply(client, vid, **data)
    assert response.headers["Location"].endswith(f"/jobs/{vid}")
    assert application_for(app, vid) is None


def test_who_can_download_an_application_cv(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app, b"SENT CV")
    login(client, APPLICANT)
    apply(client, vid)
    aid = application_for(app, vid).id
    assert cv_bytes(client, aid) == b"SENT CV"                      # the applicant themselves
    for email, expected in (("recruiter@inrole.demo", 200), ("reviewer@inrole.demo", 200),
                            ("admin@inrole.demo", 200), ("pending.recruiter@inrole.demo", 403),
                            ("candidate01@inrole.demo", 403)):
        logout(client)
        login(client, email)
        assert client.get(f"/applications/{aid}/cv").status_code == expected, email


def test_apply_page_offers_both_cv_options(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app)
    login(client, APPLICANT)
    html = client.get(f"/jobs/{vid}").get_data(as_text=True)
    assert 'value="profile"' in html and 'value="upload"' in html and 'name="cv"' in html


def test_dashboard_links_to_the_cv_that_was_sent(app, client):
    vid, _ = ids(app, "Junior Data Analyst")
    give_profile_cv(app)
    login(client, APPLICANT)
    apply(client, vid)
    assert "CV you sent" in client.get("/dashboard").get_data(as_text=True)

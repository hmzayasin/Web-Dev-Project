"""Tests for issues: profile-CV privacy (R8), timezones, removed-vacancy applicant list,
CV content checks and job list paging."""
from datetime import date, datetime, timedelta
from io import BytesIO

import pytest

from app import db, timeutil
from app.cv_files import validate_cv_upload
from app.models import User, Vacancy

from .conftest import login, post

PDF = b"%PDF-1.4 real pdf"
DOCX = b"PK\x03\x04 real docx"
DOC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1 real doc"


# ---------------- timezones ----------------
@pytest.fixture
def shanghai():
    assert timeutil.configure("Asia/Shanghai"), "install tzdata: pip install tzdata"
    yield
    timeutil.configure(timeutil.DEFAULT_TIMEZONE)


def test_stored_utc_is_shown_in_app_timezone(shanghai):
    stored = datetime(2026, 12, 1, 20, 30)                    # 20:30 UTC
    assert timeutil.format_local(stored, "%d %b %Y, %H:%M") == "02 Dec 2026, 04:30"   # UTC+8


def test_utcnow_is_naive_utc_and_close_to_real_time():
    now = timeutil.utcnow()
    assert now.tzinfo is None
    assert abs((datetime.now(timeutil.timezone.utc).replace(tzinfo=None) - now).total_seconds()) < 5


def test_today_follows_the_app_timezone(shanghai):
    local = timeutil.local_now()
    assert timeutil.local_today() == local.date()


def test_unknown_timezone_falls_back_to_utc():
    assert timeutil.configure("Not/AZone") is False and timeutil.tz_name() == "UTC"
    timeutil.configure(timeutil.DEFAULT_TIMEZONE)


def test_closing_date_shows_timezone(app, client):
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Junior Data Analyst").one().id
    html = client.get(f"/jobs/{vid}").get_data(as_text=True)
    assert "23:59" in html and timeutil.tz_name() in html


def test_timeline_times_use_app_timezone(app, client, shanghai):
    with app.app_context():
        from app.models import Application
        user = User.query.filter_by(email="applicant@inrole.demo").one()
        application = Application.query.filter_by(applicant_id=user.id).first()   # seeded, no events yet
        application.created_at = datetime(2026, 11, 20, 18, 5)                    # stored as UTC
        db.session.commit()
    login(client, "applicant@inrole.demo")
    html = client.get("/dashboard").get_data(as_text=True)
    assert "21 Nov 2026, 02:05" in html and "20 Nov 2026, 18:05" not in html     # shown as UTC+8


# ---------------- removed vacancy applicant list ----------------
def test_removed_vacancy_applicant_list_is_404_for_staff_but_not_admin(app, client):
    with app.app_context():
        v = Vacancy.query.filter_by(title="Graduate Software Developer").one()
        v.status = "removed"
        db.session.commit()
        vid = v.id
    login(client, "recruiter@inrole.demo")
    assert client.get(f"/manage/vacancies/{vid}/applicants").status_code == 404
    post(client, "/auth/logout")
    login(client, "admin@inrole.demo")
    assert client.get(f"/manage/vacancies/{vid}/applicants").status_code == 200


# ---------------- CV content checks ----------------
class Upload:
    def __init__(self, data, filename):
        self.stream, self.filename = BytesIO(data), filename


@pytest.mark.parametrize("data,name", [(PDF, "cv.pdf"), (DOCX, "cv.docx"), (DOC, "cv.doc"), (PDF, "CV.PDF")])
def test_real_files_pass(data, name):
    upload = Upload(data, name)
    ext, error = validate_cv_upload(upload)
    assert error is None and ext == name.rsplit(".", 1)[1].lower()
    assert upload.stream.tell() == 0                          # the check doesn't consume the file


@pytest.mark.parametrize("data,name", [(b"MZ\x90\x00 program", "cv.pdf"), (PDF, "cv.docx"), (b"", "cv.pdf"),
                                       (b"<html>", "cv.doc"), (PDF, "cv.exe")])
def test_renamed_or_wrong_files_fail(data, name):
    ext, error = validate_cv_upload(Upload(data, name))
    assert ext is None and error


def test_profile_rejects_renamed_program_without_using_an_upload_slot(app, client):
    login(client, "applicant@inrole.demo")
    response = post(client, "/profile", {"cv": (BytesIO(b"MZ\x90\x00"), "cv.pdf")}, content_type="multipart/form-data",
                    follow_redirects=True)
    assert "isn&#39;t a valid PDF" in response.get_data(as_text=True)
    with app.app_context():
        user = User.query.filter_by(email="applicant@inrole.demo").one()
        assert user.cv_filename is None and user.cv_upload_version == 0


def test_apply_rejects_renamed_program(app, client):
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Junior Data Analyst").one().id
    login(client, "applicant@inrole.demo")
    post(client, f"/jobs/{vid}/apply", {"cv_choice": "upload", "cv": (BytesIO(b"MZ\x90\x00"), "cv.pdf")},
         content_type="multipart/form-data")
    with app.app_context():
        from app.models import Application
        assert Application.query.filter_by(vacancy_id=vid, applicant_id=User.query.filter_by(email="applicant@inrole.demo").one().id).count() == 0


# ---------------- job list paging ----------------
def add_open_vacancies(app, n):
    with app.app_context():
        employer_id = Vacancy.query.filter_by(title="Junior Data Analyst").one().employer_id
        for i in range(n):
            db.session.add(Vacancy(employer_id=employer_id, title=f"Paging role {i:02d}", location="Galway",
                                   job_type="Contract", status="open", description="x" * 40,
                                   closing_date=timeutil.local_today() + timedelta(days=20)))
        db.session.commit()


def test_job_list_is_paginated_and_keeps_filters(app, client):
    app.config["JOBS_PER_PAGE"] = 3
    add_open_vacancies(app, 5)
    first = client.get("/jobs?location=Galway").get_data(as_text=True)
    assert "5 opportunities" in first and "Page 1 of 2" in first
    assert first.count('class="job"') == 3
    assert "location=Galway" in first and "page=2" in first      # Next link keeps the filter
    second = client.get("/jobs?location=Galway&page=2").get_data(as_text=True)
    assert second.count('class="job"') == 2 and "Page 2 of 2" in second


def test_bad_or_huge_page_numbers_are_safe(app, client):
    for page in ("abc", "-1", "999"):
        assert client.get(f"/jobs?page={page}").status_code == 200


def test_filter_drop_downs_list_distinct_values(app, client):
    add_open_vacancies(app, 4)
    html = client.get("/jobs").get_data(as_text=True)
    assert html.count('<option value="Galway"') == 1 and html.count('<option value="Contract"') == 1

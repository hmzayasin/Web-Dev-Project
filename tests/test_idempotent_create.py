"""Idempotent vacancy creation: a lost response followed by a retry must not create a duplicate."""
import re
from datetime import date, timedelta

import pytest

from app import db, idempotency
from app.idempotency import VacancyCreateRequest
from app.models import User, Vacancy

from .conftest import login, logout, post

KEY = "retry-key-0001"


def form(**over):
    data = {"title": "Retry Engineer", "location": "Dublin", "job_type": "Full-time",
            "description": "Build and test the parts of the platform that must survive bad networks. " * 2,
            "closing_date": (date.today() + timedelta(days=20)).isoformat(), "action": "save",
            "idempotency_key": KEY}
    data.update(over)
    return data


def count(app, title="Retry Engineer"):
    with app.app_context():
        return Vacancy.query.filter_by(title=title).count()


def create(client, **over):
    return post(client, "/manage/vacancies/new", form(**over))


@pytest.fixture
def recruiter(client):
    login(client, "recruiter@inrole.demo")
    return client


# ---------------- same-key retries ----------------
def test_lost_response_then_retry_creates_only_one_vacancy(app, recruiter):
    first = create(recruiter)                  # saved, but imagine this response never reached the browser
    retry = create(recruiter)                  # the browser / recruiter sends the same form again
    assert first.status_code == retry.status_code == 302
    assert count(app) == 1
    assert retry.headers["Idempotency-Replayed"] == "true"
    assert retry.headers["X-Vacancy-Id"] == first.headers["X-Vacancy-Id"]   # the original vacancy is returned


def test_retry_tells_the_recruiter_nothing_was_duplicated(app, recruiter):
    create(recruiter)
    page = post(recruiter, "/manage/vacancies/new", form(), follow_redirects=True)
    assert "no duplicate was created" in page.get_data(as_text=True)
    assert count(app) == 1


def test_many_retries_of_a_publish_still_one_vacancy(app, recruiter):
    for _ in range(4):
        create(recruiter, action="publish")
    assert count(app) == 1
    with app.app_context():
        assert Vacancy.query.filter_by(title="Retry Engineer").one().status == "open"


def test_retry_with_cosmetic_whitespace_counts_as_the_same_request(app, recruiter):
    create(recruiter)
    replay = create(recruiter, title="  Retry Engineer  ")
    assert replay.headers.get("Idempotency-Replayed") == "true" and count(app) == 1


def test_key_can_be_sent_as_a_header(app, recruiter):
    data = form()
    del data["idempotency_key"]
    headers = {"Idempotency-Key": "header-key-0001"}
    post(recruiter, "/manage/vacancies/new", data, headers=headers)
    replay = post(recruiter, "/manage/vacancies/new", data, headers=headers)
    assert replay.headers["Idempotency-Replayed"] == "true" and count(app) == 1


def test_two_retries_racing_each_other_still_create_one(app, recruiter, monkeypatch):
    create(recruiter)
    real_find, calls = idempotency.find, []

    def miss_first_lookup(user_id, key):         # the second copy checked before the first had committed
        calls.append(key)
        return None if len(calls) == 1 else real_find(user_id, key)

    monkeypatch.setattr(idempotency, "find", miss_first_lookup)
    racer = create(recruiter)
    assert len(calls) == 2                        # pre-check missed, the unique key caught it at commit
    assert racer.headers["Idempotency-Replayed"] == "true" and count(app) == 1


# ---------------- conflicting key reuse ----------------
def test_same_key_with_different_details_is_a_conflict(app, recruiter):
    create(recruiter)
    response = create(recruiter, title="Different Role Entirely")
    assert response.status_code == 409
    assert "already used to create a different vacancy" in response.get_data(as_text=True)
    assert count(app) == 1 and count(app, "Different Role Entirely") == 0


def test_same_key_with_a_different_action_is_a_conflict(app, recruiter):
    create(recruiter, action="save")
    assert create(recruiter, action="publish").status_code == 409
    with app.app_context():
        assert Vacancy.query.filter_by(title="Retry Engineer").one().status == "draft"


def test_conflict_page_offers_a_fresh_key(app, recruiter):
    create(recruiter)
    html = create(recruiter, title="Different Role Entirely").get_data(as_text=True)
    fresh = re.search(r'name="idempotency_key" value="([^"]+)"', html).group(1)
    assert fresh != KEY
    assert create(recruiter, title="Different Role Entirely", idempotency_key=fresh).status_code == 302
    assert count(app, "Different Role Entirely") == 1


# ---------------- normal creates ----------------
def test_distinct_keys_create_distinct_vacancies(app, recruiter):
    create(recruiter, idempotency_key="first-key-0001")
    create(recruiter, idempotency_key="second-key-002")
    assert count(app) == 2


def test_each_new_form_gets_its_own_key(recruiter):
    keys = [re.search(r'name="idempotency_key" value="([^"]+)"', recruiter.get("/manage/vacancies/new")
                      .get_data(as_text=True)).group(1) for _ in range(2)]
    assert keys[0] != keys[1] and all(len(k) >= 8 for k in keys)


def test_keys_are_scoped_to_the_recruiter(app, client):
    login(client, "recruiter@inrole.demo")
    create(client)
    logout(client)
    login(client, "pending.recruiter@inrole.demo")
    response = create(client)                                  # same key, different person
    assert response.headers.get("Idempotency-Replayed") is None
    assert count(app) == 2
    with app.app_context():
        assert VacancyCreateRequest.query.filter_by(key=KEY).count() == 2


def test_create_without_a_key_still_works(app, recruiter):
    data = form()
    del data["idempotency_key"]
    assert post(recruiter, "/manage/vacancies/new", data).status_code == 302
    assert count(app) == 1


def test_invalid_key_is_rejected_and_creates_nothing(app, recruiter):
    for bad in ("short", "has spaces in it", "x" * 101, "<script>alert(1)</script>"):
        assert create(recruiter, idempotency_key=bad).status_code == 400
    assert count(app) == 0


def test_validation_error_keeps_the_key_so_the_fixed_form_still_works(app, recruiter):
    response = create(recruiter, title="x")
    assert response.status_code == 400
    assert f'name="idempotency_key" value="{KEY}"' in response.get_data(as_text=True)
    assert create(recruiter).status_code == 302 and count(app) == 1


def test_expired_keys_are_forgotten(app, recruiter):
    create(recruiter)
    with app.app_context():
        record = VacancyCreateRequest.query.one()
        record.created_at -= idempotency.KEY_LIFETIME + timedelta(minutes=1)
        db.session.commit()
    create(recruiter)                                          # treated as a new request after a week
    assert count(app) == 2


def test_edit_version_check_is_unchanged(app, recruiter):
    first = create(recruiter)
    vid = int(first.headers["X-Vacancy-Id"])
    with app.app_context():
        version = db.session.get(Vacancy, vid).version
    post(recruiter, f"/manage/vacancies/{vid}/edit", form(title="Newer title", version=version))
    stale = post(recruiter, f"/manage/vacancies/{vid}/edit", form(title="Older title", version=version),
                 follow_redirects=True)
    assert "NOT applied" in stale.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Vacancy, vid).title == "Newer title"

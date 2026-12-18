from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from app import db
from app.mailer import OutboxEmail
from app.models import Application, StatusEvent, User, Vacancy

from .conftest import csrf, login, logout, pdf_file, post


def get_application_id(app, email, title):
    with app.app_context():
        user = User.query.filter_by(email=email).one()
        vacancy = Vacancy.query.filter_by(title=title).one()
        return Application.query.filter_by(
            applicant_id=user.id, vacancy_id=vacancy.id
        ).one().id


def get_vacancy_id(app, title):
    with app.app_context():
        return Vacancy.query.filter_by(title=title).one().id


def upload_cv(client):
    return client.post(
        "/profile",
        data={"cv": (BytesIO(pdf_file(b"candidate CV")), "candidate.pdf"), "csrf_token": csrf(client)},
        content_type="multipart/form-data",
    )


def test_apply_requires_cv_and_duplicate_is_rejected(app, client):
    vid = get_vacancy_id(app, "Junior Data Analyst")
    login(client, "applicant@inrole.demo")

    response = post(client, f"/jobs/{vid}/apply")
    assert response.status_code == 302
    assert response.location.endswith("/profile")
    with app.app_context():
        applicant = User.query.filter_by(email="applicant@inrole.demo").one()
        assert Application.query.filter_by(vacancy_id=vid, applicant_id=applicant.id).count() == 0

    assert upload_cv(client).status_code == 302
    response = post(client, f"/jobs/{vid}/apply")
    assert response.status_code == 302
    with app.app_context():
        applicant = User.query.filter_by(email="applicant@inrole.demo").one()
        application = Application.query.filter_by(vacancy_id=vid, applicant_id=applicant.id).one()
        assert application.status == "Submitted"
        event = StatusEvent.query.filter_by(application_id=application.id).one()
        assert event.from_status is None
        assert event.to_status == "Submitted"

    response = post(client, f"/jobs/{vid}/apply")
    assert response.status_code == 302
    with app.app_context():
        assert Application.query.filter_by(vacancy_id=vid, applicant_id=applicant.id).count() == 1


def test_apply_rejects_closed_vacancy(app, client):
    closed_vid = get_vacancy_id(app, "Customer Success Associate")
    expired_vid = get_vacancy_id(app, "Marketing Intern")
    login(client, "applicant@inrole.demo")
    upload_cv(client)

    for vid in (closed_vid, expired_vid):
        response = post(client, f"/jobs/{vid}/apply")
        assert response.status_code == 302
    with app.app_context():
        applicant = User.query.filter_by(email="applicant@inrole.demo").one()
        for vid in (closed_vid, expired_vid):
            assert Application.query.filter_by(vacancy_id=vid, applicant_id=applicant.id).count() == 0


def test_recruiter_status_json_validates_transition_note_and_csrf(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    token = csrf(client)

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Under review", "note": "Initial review", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 200
    assert response.json["status"] == "Under review"

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Offer", "note": "", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 400
    assert response.json["error"] == "That status transition is not allowed."

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Rejected", "note": "", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 400
    assert "note" in response.json["error"]

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Rejected", "note": "Does not meet requirements.", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 200
    with app.app_context():
        events = StatusEvent.query.filter_by(application_id=aid).order_by(StatusEvent.id).all()
        assert [(event.from_status, event.to_status) for event in events] == [
            ("Submitted", "Under review"), ("Under review", "Rejected")
        ]
        assert events[-1].note == "Does not meet requirements."

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Under review", "note": "", "csrf_token": "wrong"},
        headers={"X-CSRFToken": "wrong"},
    )
    assert response.status_code == 400

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Under review", "note": "", "csrf_token": 123},
    )
    assert response.status_code == 400


def test_recruiter_status_is_scoped_to_own_employer(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "pending.recruiter@inrole.demo")
    token = csrf(client)

    response = client.post(
        f"/applications/{aid}/status",
        json={"status": "Under review", "note": "", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 403


def test_applicant_can_withdraw_and_dashboard_shows_timeline(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "candidate01@inrole.demo")

    response = post(client, f"/applications/{aid}/withdraw", {"note": "Accepted another role."})
    assert response.status_code == 302
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert b"Accepted another role." in dashboard.data

    with app.app_context():
        application = db.session.get(Application, aid)
        event = StatusEvent.query.filter_by(application_id=aid).one()
        assert application.status == "Withdrawn"
        assert (event.from_status, event.to_status) == ("Submitted", "Withdrawn")


def test_applicant_can_reapply_after_withdrawing(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    vid = get_vacancy_id(app, "Graduate Software Developer")
    login(client, "candidate01@inrole.demo")
    post(client, f"/applications/{aid}/withdraw", {"note": "Changing role."})
    upload_cv(client)

    response = post(client, f"/jobs/{vid}/apply")
    assert response.status_code == 302
    with app.app_context():
        application = db.session.get(Application, aid)
        assert application.status == "Submitted"
        event = StatusEvent.query.filter_by(application_id=aid).order_by(StatusEvent.id.desc()).first()
        assert (event.from_status, event.to_status) == ("Withdrawn", "Submitted")


def test_applicant_accepting_offer_withdraws_other_active_applications(app, client):
    accepted_id = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    withdrawn_id = get_application_id(app, "candidate01@inrole.demo", "Junior Data Analyst")
    with app.app_context():
        accepted = db.session.get(Application, accepted_id)
        withdrawn = db.session.get(Application, withdrawn_id)
        accepted.status = "Offer"
        withdrawn.status = "Under review"
        user = User.query.filter_by(email="candidate01@inrole.demo").one()
        rejected_vacancy = Vacancy.query.filter_by(title="Backend Engineer (Python)").one()
        rejected = Application(
            vacancy_id=rejected_vacancy.id,
            applicant_id=user.id,
            status="Rejected",
        )
        db.session.add(rejected)
        db.session.commit()
        rejected_id = rejected.id

    login(client, "candidate01@inrole.demo")
    response = post(client, f"/applications/{accepted_id}/accept-offer")
    assert response.status_code == 302
    assert response.location.endswith("/dashboard")

    with app.app_context():
        accepted = db.session.get(Application, accepted_id)
        withdrawn = db.session.get(Application, withdrawn_id)
        rejected = db.session.get(Application, rejected_id)
        assert accepted.status == "Accepted"
        assert withdrawn.status == "Withdrawn"
        assert rejected.status == "Rejected"
        accepted_event = StatusEvent.query.filter_by(
            application_id=accepted_id, to_status="Accepted"
        ).one()
        withdrawn_event = StatusEvent.query.filter_by(
            application_id=withdrawn_id, to_status="Withdrawn"
        ).one()
        assert accepted_event.from_status == "Offer"
        assert withdrawn_event.from_status == "Under review"
        assert "accepted another offer" in withdrawn_event.note
        assert OutboxEmail.query.filter(
            OutboxEmail.to_address == "recruiter@inrole.demo",
            OutboxEmail.subject.like("Offer accepted:%"),
        ).count() == 1
        assert OutboxEmail.query.filter(
            OutboxEmail.to_address == "recruiter@inrole.demo",
            OutboxEmail.subject.like("Application withdrawn:%"),
        ).count() == 1


def test_applicant_can_accept_only_an_offer_they_own_and_only_one_offer(app, client):
    first_offer_id = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    second_offer_id = get_application_id(app, "candidate01@inrole.demo", "Junior Data Analyst")
    with app.app_context():
        db.session.get(Application, first_offer_id).status = "Offer"
        db.session.get(Application, second_offer_id).status = "Offer"
        db.session.commit()

    login(client, "candidate02@inrole.demo")
    assert post(client, f"/applications/{first_offer_id}/accept-offer").status_code == 403
    logout(client)
    login(client, "candidate01@inrole.demo")

    post(client, f"/applications/{first_offer_id}/accept-offer")
    post(client, f"/applications/{second_offer_id}/accept-offer", follow_redirects=True)
    with app.app_context():
        assert db.session.get(Application, first_offer_id).status == "Accepted"
        assert db.session.get(Application, second_offer_id).status == "Withdrawn"

        with pytest.raises(IntegrityError):
            db.session.get(Application, second_offer_id).status = "Accepted"
            db.session.commit()
        db.session.rollback()


def test_accept_offer_is_only_available_for_offer_status(app, client):
    application_id = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "candidate01@inrole.demo")

    response = post(client, f"/applications/{application_id}/accept-offer", follow_redirects=True)
    assert b"Only an offer can be accepted" in response.data
    with app.app_context():
        assert db.session.get(Application, application_id).status == "Submitted"
        assert StatusEvent.query.filter_by(to_status="Accepted").count() == 0


def test_dashboard_shows_accept_offer_action_and_hides_it_after_acceptance(app, client):
    application_id = get_application_id(app, "candidate05@inrole.demo", "Graduate Software Developer")
    login(client, "candidate05@inrole.demo")

    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Accept offer" in dashboard
    assert "withdraw your other active applications" in dashboard

    post(client, f"/applications/{application_id}/accept-offer")
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Accept offer" not in dashboard
    assert "Accepted" in dashboard


def test_demo_unaccept_restores_offer_and_applications_withdrawn_by_it(app, client):
    accepted_id = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    other_id = get_application_id(app, "candidate01@inrole.demo", "Junior Data Analyst")
    with app.app_context():
        db.session.get(Application, accepted_id).status = "Offer"
        db.session.get(Application, other_id).status = "Under review"
        db.session.commit()

    login(client, "candidate01@inrole.demo")
    post(client, f"/applications/{accepted_id}/accept-offer")
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Undo acceptance (demo)" in dashboard

    post(client, f"/applications/{accepted_id}/unaccept-offer")
    with app.app_context():
        accepted = db.session.get(Application, accepted_id)
        other = db.session.get(Application, other_id)
        assert accepted.status == "Offer"
        assert other.status == "Under review"
        assert StatusEvent.query.filter_by(
            application_id=accepted_id, from_status="Accepted", to_status="Offer"
        ).count() == 1
        assert StatusEvent.query.filter_by(
            application_id=other_id, from_status="Withdrawn", to_status="Under review"
        ).count() == 1

    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Accept offer" in dashboard
    assert "Undo acceptance (demo)" not in dashboard

    post(client, f"/applications/{accepted_id}/accept-offer")
    with app.app_context():
        assert db.session.get(Application, accepted_id).status == "Accepted"
        assert db.session.get(Application, other_id).status == "Withdrawn"


def test_demo_unaccept_does_not_restore_applications_changed_after_acceptance(app, client):
    accepted_id = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    other_id = get_application_id(app, "candidate01@inrole.demo", "Junior Data Analyst")
    with app.app_context():
        db.session.get(Application, accepted_id).status = "Offer"
        db.session.get(Application, other_id).status = "Submitted"
        db.session.commit()

    login(client, "candidate01@inrole.demo")
    post(client, f"/applications/{accepted_id}/accept-offer")
    with app.app_context():
        other = db.session.get(Application, other_id)
        other.status = "Rejected"
        db.session.add(StatusEvent(
            application_id=other_id,
            from_status="Withdrawn",
            to_status="Rejected",
            note="Changed after acceptance.",
            created_by_id=other.applicant_id,
        ))
        db.session.commit()

    post(client, f"/applications/{accepted_id}/unaccept-offer")
    with app.app_context():
        assert db.session.get(Application, accepted_id).status == "Offer"
        assert db.session.get(Application, other_id).status == "Rejected"


def test_demo_unaccept_is_disabled_when_demo_mode_is_off(app, client):
    application_id = get_application_id(app, "candidate05@inrole.demo", "Graduate Software Developer")
    with app.app_context():
        application = db.session.get(Application, application_id)
        application.status = "Accepted"
        db.session.commit()
    app.config["DEMO_MODE"] = False

    login(client, "candidate05@inrole.demo")
    assert b"Undo acceptance (demo)" not in client.get("/dashboard").data
    assert client.post(
        f"/applications/{application_id}/unaccept-offer",
        data={"csrf_token": csrf(client)},
    ).status_code == 404


def test_stale_status_update_returns_conflict_without_changing_status(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "recruiter@inrole.demo")
    token = csrf(client)

    response = client.post(
        f"/applications/{aid}/status",
        json={
            "status": "Under review",
            "note": "",
            "observed_status": "Shortlisted",
            "csrf_token": token,
        },
        headers={"X-CSRFToken": token},
    )
    assert response.status_code == 409
    assert "Reload" in response.json["error"]
    with app.app_context():
        assert db.session.get(Application, aid).status == "Submitted"


def test_dashboard_shows_seeded_status_without_event_history(client):
    login(client, "applicant@inrole.demo")
    response = client.get("/dashboard")
    assert response.status_code == 200
    assert b"Shortlisted" in response.data
    assert b"Further status updates will appear here." in response.data


# (S): Cover the dashboard notice shown while an employer is suspended.
def test_applicant_dashboard_explains_suspended_employer(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    vid = get_vacancy_id(app, "Graduate Software Developer")
    with app.app_context():
        employer_id = db.session.get(Application, aid).vacancy.employer_id

    login(client, "admin@inrole.demo")
    assert post(client, f"/moderation/employer/{employer_id}/suspend").status_code == 302
    logout(client)
    login(client, "candidate01@inrole.demo")

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert b"This employer is under review" in dashboard.data
    assert f'href="/jobs/{vid}"'.encode() not in dashboard.data
    assert b"Graduate Software Developer" in dashboard.data


def test_applicant_cannot_withdraw_another_users_application(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    login(client, "applicant@inrole.demo")
    response = post(client, f"/applications/{aid}/withdraw")
    assert response.status_code == 403


def test_application_cv_download_is_scoped_to_vacancy_owner(app, client):
    aid = get_application_id(app, "candidate03@inrole.demo", "Graduate Software Developer")
    with app.app_context():
        application = db.session.get(Application, aid)
        filename = "candidate_cv.pdf"
        application.applicant.cv_filename = filename
        db.session.commit()
        Path(app.config["UPLOAD_FOLDER"], filename).write_bytes(b"private CV")

    login(client, "recruiter@inrole.demo")
    response = client.get(f"/applications/{aid}/cv")
    assert response.status_code == 200
    assert response.data == b"private CV"

    logout(client)
    login(client, "pending.recruiter@inrole.demo")
    assert client.get(f"/applications/{aid}/cv").status_code == 403

    logout(client)
    login(client, "admin@inrole.demo")
    assert client.get(f"/applications/{aid}/cv").data == b"private CV"


def test_suspended_employer_staff_cannot_access_applications_or_cvs(app, client):
    aid = get_application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    vid = get_vacancy_id(app, "Graduate Software Developer")
    with app.app_context():
        employer_id = db.session.get(Vacancy, vid).employer_id

    login(client, "admin@inrole.demo")
    assert post(client, f"/moderation/employer/{employer_id}/suspend").status_code == 302

    for email in ("recruiter@inrole.demo", "reviewer@inrole.demo"):
        logout(client)
        login(client, email)
        assert client.get(f"/manage/vacancies/{vid}/applicants").status_code == 403
        assert client.get(f"/applications/{aid}/cv").status_code == 403

        if email == "recruiter@inrole.demo":
            token = csrf(client)
            response = client.post(
                f"/applications/{aid}/status",
                json={"status": "Under review", "note": ""},
                headers={"X-CSRFToken": token},
            )
            assert response.status_code == 403

    with app.app_context():
        application = db.session.get(Application, aid)
        assert application.status == "Submitted"
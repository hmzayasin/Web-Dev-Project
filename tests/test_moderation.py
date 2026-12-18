import pytest

from app import db
from app.models import (
    Application, DecisionTemplate, Employer, ModerationAction, Report,
    ReviewerFeedback, StatusEvent, User, Vacancy,
)

from .conftest import login, logout, post


def vacancy_id(app, title):
    with app.app_context():
        return Vacancy.query.filter_by(title=title).one().id


def test_moderation_queue_requires_admin(client):
    assert client.get("/moderation").status_code == 302
    login(client, "reviewer@inrole.demo")
    assert client.get("/moderation").status_code == 403
    logout(client)
    login(client, "admin@inrole.demo")
    assert client.get("/moderation").status_code == 200


def test_moderation_queue_highlights_selected_dismissed_tab(client):
    login(client, "admin@inrole.demo")
    response = client.get("/moderation?status=dismissed")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'class="btn small" href="/moderation?status=dismissed" aria-current="page"' in html


# F11 / #16 (S): Verify visible-vacancy reporting and open-report deduplication.
def test_applicant_can_report_vacancy(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    login(client, "applicant@inrole.demo")
    assert client.get(f"/jobs/{vid}/report").status_code == 200
    report_data = {
        "reason": "Misleading information",
        "details": "The salary and role description do not match.",
    }
    response = post(client, f"/jobs/{vid}/report", report_data)
    assert response.status_code == 302
    assert post(client, f"/jobs/{vid}/report", report_data).status_code == 302
    with app.app_context():
        reports = Report.query.filter_by(
            reporter_id=User.query.filter_by(email="applicant@inrole.demo").one().id,
            vacancy_id=vid,
        ).all()
        assert len(reports) == 1
        report = reports[0]
        assert report.reason == "Misleading information"
        assert report.status == "open"


def test_applicant_cannot_report_a_draft_vacancy(app, client):
    vid = vacancy_id(app, "UX Research Assistant")
    login(client, "applicant@inrole.demo")

    assert client.get(f"/jobs/{vid}/report").status_code == 404
    assert post(client, f"/jobs/{vid}/report", {
        "reason": "Misleading information",
        "details": "This draft is not publicly visible.",
    }).status_code == 404
    with app.app_context():
        assert Report.query.filter_by(vacancy_id=vid).count() == 0


def test_new_vacancy_report_is_allowed_after_previous_report_is_resolved(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    report_data = {"reason": "Spam", "details": "Repeated advertising"}
    login(client, "applicant@inrole.demo")
    assert post(client, f"/jobs/{vid}/report", report_data).status_code == 302

    logout(client)
    login(client, "admin@inrole.demo")
    with app.app_context():
        report_id = Report.query.filter_by(vacancy_id=vid).one().id
    assert post(client, f"/moderation/reports/{report_id}/resolve").status_code == 302

    logout(client)
    login(client, "applicant@inrole.demo")
    assert post(client, f"/jobs/{vid}/report", report_data).status_code == 302
    with app.app_context():
        reports = Report.query.filter_by(vacancy_id=vid).order_by(Report.id).all()
        assert [report.status for report in reports] == ["resolved", "open"]


# F11 / #16 (S): Verify employer-report deduplication is separate from vacancy reports.
def test_applicant_can_report_employer(app, client):
    login(client, "applicant@inrole.demo")
    with app.app_context():
        employer_id = Employer.query.filter_by(name="Northstar Technologies").one().id
    vid = vacancy_id(app, "Graduate Software Developer")
    assert post(client, f"/jobs/{vid}/report", {
        "reason": "Spam",
        "details": "A report about this vacancy.",
    }).status_code == 302
    report_data = {
        "reason": "Scam or fraud",
        "details": "The employer requested payment.",
    }
    response = post(client, f"/employers/{employer_id}/report", report_data)
    assert response.status_code == 302
    assert post(client, f"/employers/{employer_id}/report", report_data).status_code == 302
    with app.app_context():
        reports = Report.query.filter_by(
            reporter_id=User.query.filter_by(email="applicant@inrole.demo").one().id,
            vacancy_id=None,
            employer_id=employer_id,
        ).all()
        assert len(reports) == 1
        assert reports[0].reason == "Scam or fraud"


# F12 / F13 (S): Verify admin vacancy moderation and application withdrawal on removal.
def test_removed_vacancy_disappears_from_operational_views(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    login(client, "admin@inrole.demo")
    post(client, f"/moderation/vacancy/{vid}/hide")
    with app.app_context():
        assert db.session.get(Vacancy, vid).status == "hidden"
    assert "Graduate Software Developer" in client.get("/moderation").get_data(as_text=True)

    post(client, f"/moderation/vacancy/{vid}/remove", {"reason": "Verified as misleading"})
    with app.app_context():
        vacancy = db.session.get(Vacancy, vid)
        assert vacancy.status == "removed"
        assert vacancy.removal_reason == "Verified as misleading"
        for application in Application.query.filter_by(vacancy_id=vid).all():
            assert application.status in ("Rejected", "Withdrawn", "Vacancy withdrawn")

        assert ModerationAction.query.filter_by(target_type="vacancy", target_id=vid).count() == 2

    assert "Graduate Software Developer" not in client.get("/moderation").get_data(as_text=True)
    assert "Graduate Software Developer" not in client.get("/manage/vacancies/").get_data(as_text=True)
    assert "Graduate Software Developer" not in client.get("/dashboard").get_data(as_text=True)
    assert client.get(f"/jobs/{vid}").status_code == 404

    post(client, f"/moderation/vacancy/{vid}/restore")
    with app.app_context():
        assert db.session.get(Vacancy, vid).status == "removed"


@pytest.mark.parametrize("initial_status", ["draft", "open", "closed"])
def test_vacancy_hide_and_restore_preserves_previous_status(app, client, initial_status):
    with app.app_context():
        vacancy = Vacancy.query.filter_by(title="Graduate Software Developer").one()
        vacancy.status = initial_status
        vacancy.status_before_hidden = None
        vacancy.hidden_by_employer_suspension = False
        db.session.commit()
        vid = vacancy.id

    login(client, "admin@inrole.demo")
    assert post(client, f"/moderation/vacancy/{vid}/hide").status_code == 302
    with app.app_context():
        vacancy = db.session.get(Vacancy, vid)
        assert vacancy.status == "hidden"
        assert vacancy.status_before_hidden == initial_status
    assert post(client, f"/moderation/vacancy/{vid}/restore").status_code == 302
    with app.app_context():
        vacancy = db.session.get(Vacancy, vid)
        assert vacancy.status == initial_status
        assert vacancy.status_before_hidden is None
        assert not vacancy.hidden_by_employer_suspension


def test_admin_publish_sets_vacancy_open(app, client):
    vid = vacancy_id(app, "UX Research Assistant")
    login(client, "admin@inrole.demo")

    assert post(client, f"/moderation/vacancy/{vid}/publish").status_code == 302
    with app.app_context():
        assert db.session.get(Vacancy, vid).status == "open"


def test_legacy_hidden_vacancy_without_saved_status_restores_closed(app, client):
    with app.app_context():
        vacancy = Vacancy.query.filter_by(title="Graduate Software Developer").one()
        vacancy.status = "hidden"
        vacancy.status_before_hidden = None
        vacancy.hidden_by_employer_suspension = False
        db.session.commit()
        vid = vacancy.id

    login(client, "admin@inrole.demo")
    assert post(client, f"/moderation/vacancy/{vid}/restore").status_code == 302
    with app.app_context():
        assert db.session.get(Vacancy, vid).status == "closed"


def test_removal_withdraws_active_applications_and_keeps_terminal(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    login(client, "admin@inrole.demo")
    post(client, f"/moderation/vacancy/{vid}/remove", {"reason": "Vacancy removed"})
    with app.app_context():
        applications = Application.query.filter_by(vacancy_id=vid).all()
        changed = [a for a in applications if a.status == "Vacancy withdrawn"]
        assert changed
        assert all(a.status != "Vacancy withdrawn" or
                   StatusEvent.query.filter_by(application_id=a.id, to_status="Vacancy withdrawn").count() >= 1
                   for a in applications)


def test_removing_vacancy_preserves_an_accepted_offer(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    with app.app_context():
        application = Application.query.filter_by(vacancy_id=vid).first()
        application.status = "Accepted"
        application_id = application.id
        db.session.commit()

    login(client, "admin@inrole.demo")
    post(client, f"/moderation/vacancy/{vid}/remove", {"reason": "Vacancy removed"})

    with app.app_context():
        assert db.session.get(Application, application_id).status == "Accepted"
        assert StatusEvent.query.filter_by(
            application_id=application_id, to_status="Vacancy withdrawn"
        ).count() == 0


def test_admin_verify_and_suspend_employer(app, client):
    login(client, "admin@inrole.demo")
    with app.app_context():
        employer = Employer.query.filter_by(name="Harbour Digital").one()
        employer_id = employer.id
    post(client, f"/moderation/employer/{employer_id}/verify")
    with app.app_context():
        assert db.session.get(Employer, employer_id).status == "verified"

    post(client, f"/moderation/employer/{employer_id}/suspend")
    with app.app_context():
        assert db.session.get(Employer, employer_id).status == "suspended"
        assert Vacancy.query.filter_by(employer_id=employer_id).first().status == "hidden"

    post(client, f"/moderation/employer/{employer_id}/verify")
    with app.app_context():
        assert db.session.get(Employer, employer_id).status == "verified"
        assert Vacancy.query.filter_by(employer_id=employer_id).first().status == "open"


def test_unsuspend_restores_only_vacancies_hidden_by_suspension(app, client):
    with app.app_context():
        employer = Employer.query.filter_by(name="Northstar Technologies").one()
        employer_id = employer.id
        manually_hidden = Vacancy.query.filter_by(title="Backend Engineer (Python)").one()
        open_vacancy = Vacancy.query.filter_by(title="Graduate Software Developer").one()
        closed_vacancy = Vacancy.query.filter_by(title="Customer Success Associate").one()
        draft_vacancy = Vacancy.query.filter_by(title="UX Research Assistant").one()
        manually_hidden_id = manually_hidden.id
        open_vacancy_id = open_vacancy.id
        closed_vacancy_id = closed_vacancy.id
        draft_vacancy_id = draft_vacancy.id

    login(client, "admin@inrole.demo")
    assert post(client, f"/moderation/vacancy/{manually_hidden_id}/hide").status_code == 302
    assert post(client, f"/moderation/employer/{employer_id}/suspend").status_code == 302
    with app.app_context():
        manually_hidden = db.session.get(Vacancy, manually_hidden_id)
        assert manually_hidden.status == "hidden"
        assert manually_hidden.status_before_hidden == "open"
        assert not manually_hidden.hidden_by_employer_suspension

    assert post(client, f"/moderation/employer/{employer_id}/unsuspend").status_code == 302
    with app.app_context():
        assert db.session.get(Employer, employer_id).status == "verified"
        assert db.session.get(Vacancy, open_vacancy_id).status == "open"
        assert db.session.get(Vacancy, closed_vacancy_id).status == "closed"
        assert db.session.get(Vacancy, draft_vacancy_id).status == "draft"
        manually_hidden = db.session.get(Vacancy, manually_hidden_id)
        assert manually_hidden.status == "hidden"
        assert manually_hidden.status_before_hidden == "open"


# F15 (S): Verify feedback persistence and employer-scoped reviewer/recruiter access.
def test_reviewer_feedback_is_scoped_to_owner_and_persisted(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    login(client, "reviewer@inrole.demo")
    with app.app_context():
        application = Application.query.filter_by(vacancy_id=vid).first()
        aid = application.id

    assert post(client, f"/applications/{aid}/feedback", {
        "comments": "Strong relevant experience and clear examples.",
        "recommendation": "Proceed",
    }).status_code == 302
    assert post(client, f"/applications/{aid}/feedback", {
        "comments": "A later review recommends a hold.",
        "recommendation": "Hold",
    }).status_code == 302
    with app.app_context():
        feedback = (ReviewerFeedback.query.filter_by(application_id=aid)
                    .order_by(ReviewerFeedback.id.desc()).first())
        assert feedback.recommendation == "Hold"

    logout(client)
    login(client, "recruiter@inrole.demo")
    response = client.get(f"/applications/{aid}/feedback")
    assert response.status_code == 200
    assert b"Strong relevant experience" in response.data
    assert b"Save feedback" not in response.data
    assert post(client, f"/applications/{aid}/feedback", {
        "comments": "Recruiter should not create reviewer feedback.",
        "recommendation": "Hold",
    }).status_code == 403

    applicants = client.get(f"/manage/vacancies/{vid}/applicants")
    assert b"Hold" in applicants.data
    assert b"Proceed" not in applicants.data
    assert b"Latest recommendation" in applicants.data

    logout(client)
    with app.app_context():
        Employer.query.filter_by(name="Harbour Digital").one().status = "verified"
        db.session.commit()
    login(client, "pending.recruiter@inrole.demo")
    assert client.get(f"/applications/{aid}/feedback").status_code == 403

    logout(client)
    login(client, "admin@inrole.demo")
    assert client.get(f"/applications/{aid}/feedback").status_code == 200
    assert post(client, f"/applications/{aid}/feedback", {
        "comments": "Only reviewers should create feedback.",
        "recommendation": "Hold",
    }).status_code == 403

    logout(client)
    login(client, "applicant@inrole.demo")
    assert client.get(f"/applications/{aid}/feedback").status_code == 403


# F11 / F16 (S): Verify report resolution and decision-template management.
def test_admin_report_resolution_and_decision_template(app, client):
    vid = vacancy_id(app, "Graduate Software Developer")
    login(client, "applicant@inrole.demo")
    post(client, f"/jobs/{vid}/report", {"reason": "Spam", "details": "Repeated advertising"})

    logout(client)
    login(client, "admin@inrole.demo")
    with app.app_context():
        report = Report.query.filter_by(vacancy_id=vid).one()
        report_id = report.id
    post(client, f"/moderation/reports/{report_id}/resolve", {"reason": "Reviewed"})
    with app.app_context():
        assert db.session.get(Report, report_id).status == "resolved"

    post(client, "/moderation/templates", {
        "name": "Misleading listing",
        "subject": "Listing removed",
        "body": "This listing was removed after review.",
    })
    with app.app_context():
        assert DecisionTemplate.query.filter_by(name="Misleading listing").count() == 1
    queue_html = client.get("/moderation").get_data(as_text=True)
    assert 'class="panel decision-template-form"' in queue_html
    assert 'id="template-body"' in queue_html

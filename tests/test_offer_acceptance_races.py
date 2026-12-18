"""Edge cases for accepting an offer: two requests racing, and an offer that changed under the applicant.

H's accept-offer route checks "has this applicant already accepted?" and then writes. A second
request can land BETWEEN that check and the write (two tabs, a double click, a retry). These tests
simulate that gap by letting a competing acceptance commit in the middle of the first request.
"""
from contextlib import contextmanager

from sqlalchemy import event

from app import db
from app.models import Application, StatusEvent, User
from app.mailer import OutboxEmail

from .conftest import login, post


def _application_id(app, email, title):
    with app.app_context():
        user = User.query.filter_by(email=email).one()
        return Application.query.join(Application.vacancy).filter(
            Application.applicant_id == user.id, Application.vacancy.has(title=title)).one().id


def _two_offers(app):
    first = _application_id(app, "candidate01@inrole.demo", "Graduate Software Developer")
    second = _application_id(app, "candidate01@inrole.demo", "Junior Data Analyst")
    with app.app_context():
        db.session.get(Application, first).status = "Offer"
        db.session.get(Application, second).status = "Offer"
        db.session.commit()
    return sorted((first, second))          # (lower id, higher id)


@contextmanager
def competing_request_before_next_write(app, sql, params=()):
    """Run `sql` once, right before the next request's FIRST database write.

    That is the gap a real second request would land in: after this request has read the data
    (and decided it is fine to go ahead) but before it has written anything.
    """
    fired = []

    def hook(connection, cursor, statement, parameters, context, executemany):
        text_ = statement.lstrip().upper()
        if not fired and text_.startswith(("UPDATE APPLICATION", "INSERT INTO STATUS_EVENT")):
            fired.append(True)
            raw = cursor.connection           # the competing request commits on its own
            raw.execute(sql, params)
            raw.commit()

    with app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield fired
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def test_a_competing_acceptance_in_the_gap_is_not_silently_overwritten(app, client):
    lower_id, higher_id = _two_offers(app)
    # Meanwhile another request accepts the LOWER id offer and withdraws the other one.
    login(client, "candidate01@inrole.demo")
    with competing_request_before_next_write(
        app,
        "UPDATE application SET status = CASE id WHEN ? THEN 'Accepted' ELSE 'Withdrawn' END "
        "WHERE id IN (?, ?)",
        (lower_id, lower_id, higher_id),
    ) as fired:
        # ... and this request is for the higher id offer, having read both as "Offer" earlier.
        response = post(client, f"/applications/{higher_id}/accept-offer", follow_redirects=True)
    assert fired

    assert response.status_code == 200
    with app.app_context():
        statuses = {a.id: a.status for a in Application.query.filter(
            Application.id.in_((lower_id, higher_id)))}
        # exactly one accepted offer, and it is the one that was accepted first
        assert statuses == {lower_id: "Accepted", higher_id: "Withdrawn"}
        assert Application.query.filter_by(status="Accepted").count() == 1
        # the losing request must not have recorded a fake acceptance or told the recruiter one happened
        assert StatusEvent.query.filter_by(application_id=higher_id, to_status="Accepted").count() == 0
        assert OutboxEmail.query.filter(OutboxEmail.subject.like("Offer accepted:%")).count() == 0
    assert b"no longer" in response.data or b"already accepted" in response.data


def test_accepting_an_offer_that_the_recruiter_just_changed_does_nothing(app, client):
    lower_id, higher_id = _two_offers(app)
    # An administrator removes the vacancy (offer becomes 'Vacancy withdrawn') in the gap.
    login(client, "candidate01@inrole.demo")
    with competing_request_before_next_write(
        app, "UPDATE application SET status = 'Vacancy withdrawn' WHERE id = ?", (higher_id,),
    ) as fired:
        response = post(client, f"/applications/{higher_id}/accept-offer", follow_redirects=True)
    assert fired

    with app.app_context():
        assert db.session.get(Application, higher_id).status == "Vacancy withdrawn"
        assert Application.query.filter_by(status="Accepted").count() == 0
        # the other offer is left alone because nothing was accepted
        assert db.session.get(Application, lower_id).status == "Offer"
    assert b"no longer" in response.data


def test_double_click_on_accept_records_one_acceptance(app, client):
    lower_id, higher_id = _two_offers(app)
    login(client, "candidate01@inrole.demo")
    post(client, f"/applications/{higher_id}/accept-offer")
    second = post(client, f"/applications/{higher_id}/accept-offer", follow_redirects=True)
    assert second.status_code == 200
    with app.app_context():
        assert StatusEvent.query.filter_by(application_id=higher_id, to_status="Accepted").count() == 1
        assert OutboxEmail.query.filter(OutboxEmail.subject.like("Offer accepted:%")).count() == 1
        assert db.session.get(Application, lower_id).status == "Withdrawn"


def test_accepted_offer_cannot_be_withdrawn_or_updated_by_the_recruiter(app, client):
    lower_id, higher_id = _two_offers(app)
    login(client, "candidate01@inrole.demo")
    post(client, f"/applications/{higher_id}/accept-offer")
    # the applicant cannot withdraw the accepted offer through the withdraw route
    post(client, f"/applications/{higher_id}/withdraw", {"note": ""})
    with app.app_context():
        assert db.session.get(Application, higher_id).status == "Accepted"

    client.get("/auth/login")            # keep the session simple; log in as the recruiter
    from .conftest import logout
    logout(client)
    login(client, "recruiter@inrole.demo")
    token = "test-token"
    with client.session_transaction() as session:
        session["_csrf_token"] = token
    response = client.post(
        f"/applications/{higher_id}/status",
        json={"status": "Rejected", "note": "", "observed_status": "Accepted", "csrf_token": token},
        headers={"X-CSRFToken": token},
    )
    assert response.status_code in (400, 409)
    with app.app_context():
        assert db.session.get(Application, higher_id).status == "Accepted"


def test_cv_of_an_accepted_offer_is_deleted_after_the_retention_period_like_any_finished_application(app):
    from datetime import timedelta
    from pathlib import Path
    from app.retention import purge_expired_cvs
    from app.timeutil import utcnow

    lower_id, _ = _two_offers(app)
    folder = Path(app.config["UPLOAD_FOLDER"])
    with app.app_context():
        application = db.session.get(Application, lower_id)
        application.status = "Accepted"
        application.cv_filename = f"app_accepted_{lower_id}.pdf"
        (folder / application.cv_filename).write_bytes(b"%PDF-1.4 old")
        for status_event in StatusEvent.query.filter_by(application_id=lower_id).all():
            db.session.delete(status_event)
        application.created_at = utcnow() - timedelta(days=200)
        db.session.commit()
        stored = folder / application.cv_filename
        assert purge_expired_cvs() >= 1
        application = db.session.get(Application, lower_id)
        assert application.cv_filename is None and application.cv_removed_at is not None
        assert application.status == "Accepted"           # the record stays, only the personal document goes
    assert not stored.exists()

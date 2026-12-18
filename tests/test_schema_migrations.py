import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.schema_migrations import upgrade_schema


def test_upgrade_adds_moderation_columns_to_existing_vacancy_table():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE vacancy (id INTEGER PRIMARY KEY, title VARCHAR(140) NOT NULL)"
            ))
            connection.execute(text("INSERT INTO vacancy (id, title) VALUES (1, 'Existing role')"))
            connection.execute(text("CREATE TABLE user (id INTEGER PRIMARY KEY)"))
            connection.execute(text("INSERT INTO user (id) VALUES (1)"))

        upgrade_schema(engine)
        upgrade_schema(engine)

        columns = {column["name"] for column in inspect(engine).get_columns("vacancy")}
        assert {"version", "closing_date", "removal_reason", "removed_at",
                "status_before_hidden", "hidden_by_employer_suspension"} <= columns
        user_columns = {column["name"] for column in inspect(engine).get_columns("user")}
        assert "cv_upload_version" in user_columns
        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT title, version, closing_date, removal_reason, removed_at, "
                     "status_before_hidden, hidden_by_employer_suspension FROM vacancy WHERE id = 1")
            ).one()
            upload_version = connection.execute(
                text("SELECT cv_upload_version FROM user WHERE id = 1")
            ).scalar_one()
        assert row == ("Existing role", 1, None, None, None, None, 0)
        assert upload_version == 0
    finally:
        engine.dispose()


def test_upgrade_adds_message_idempotency_column_and_unique_index():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE message ("
                "id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL, "
                "sender_id INTEGER NOT NULL, body TEXT NOT NULL)"
            ))

        upgrade_schema(engine)
        upgrade_schema(engine)

        columns = {column["name"] for column in inspect(engine).get_columns("message")}
        indexes = {index["name"] for index in inspect(engine).get_indexes("message")}
        assert "idempotency_key" in columns
        assert "uq_message_idempotency" in indexes

        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO message (application_id, sender_id, body, idempotency_key) "
                "VALUES (1, 2, 'first', 'same-key')"
            ))
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO message (application_id, sender_id, body, idempotency_key) "
                    "VALUES (1, 2, 'duplicate', 'same-key')"
                ))
    finally:
        engine.dispose()


def test_upgrade_adds_unique_accepted_offer_index():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE application ("
                "id INTEGER PRIMARY KEY, applicant_id INTEGER NOT NULL, "
                "vacancy_id INTEGER NOT NULL, status VARCHAR(30) NOT NULL)"
            ))

        upgrade_schema(engine)
        upgrade_schema(engine)

        indexes = {index["name"] for index in inspect(engine).get_indexes("application")}
        assert "uq_one_accepted_offer_per_applicant" in indexes

        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO application (applicant_id, vacancy_id, status) "
                "VALUES (1, 1, 'Accepted')"
            ))
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO application (applicant_id, vacancy_id, status) "
                    "VALUES (1, 2, 'Accepted')"
                ))
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO application (applicant_id, vacancy_id, status) "
                "VALUES (1, 3, 'Withdrawn')"
            ))
    finally:
        engine.dispose()

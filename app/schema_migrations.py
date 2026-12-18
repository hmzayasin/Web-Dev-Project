from sqlalchemy import inspect, text


def upgrade_schema(engine):
    """Apply additive changes needed by databases created before current features."""
    additions = {
        "user": {
            "cv_upload_version": "INTEGER NOT NULL DEFAULT 0",
        },
        "application": {
            "cv_filename": "VARCHAR(255)",                # per-application CV copy
            "cv_removed_at": "DATETIME",                  # M: CV retention / account deletion
        },
        "message": {
            "idempotency_key": "VARCHAR(128)",
        },
        "vacancy": {
            "removal_reason": "TEXT",
            "removed_at": "DATETIME",
            "closing_date": "DATE",                       # J: R2 closing date
            "version": "INTEGER NOT NULL DEFAULT 1",      # J: optimistic locking
            # #13 (S): Keep pre-existing databases compatible with moderation status restoration.
            "status_before_hidden": "VARCHAR(20)",
            "hidden_by_employer_suspension": "BOOLEAN NOT NULL DEFAULT 0",
        },
        "outbox_email": {
            "claim_token": "VARCHAR(36)",
            "claimed_until": "DATETIME",
        },
    }

    with engine.begin() as connection:
        inspector = inspect(connection)
        for table_name, columns in additions.items():
            if not inspector.has_table(table_name):
                continue
            existing = {column["name"] for column in inspector.get_columns(table_name)}
            for column_name, column_type in columns.items():
                if column_name not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"
                    ))
                    existing.add(column_name)
        if inspector.has_table("message"):
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_message_idempotency "
                "ON message (application_id, sender_id, idempotency_key)"
            ))
        if inspector.has_table("application"):
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_one_accepted_offer_per_applicant "
                "ON application (applicant_id) WHERE status = 'Accepted'"
            ))

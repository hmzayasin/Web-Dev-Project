"""CV data retention (issue: account self-service and CV data retention).

Rule: when an application is finished (Rejected, Withdrawn, Vacancy withdrawn or Accepted), the copy of the
CV sent with it is kept for CV_RETENTION_DAYS (default 180) after it finished, then deleted.
The application record and its status history stay, so employers keep a correct history (R5),
but the personal document is no longer stored.

It runs automatically when the app starts, and can be run by hand with:  flask --app run purge-cvs
"""
from datetime import timedelta

import click
from flask import current_app

from app import db
from app.cv_files import remove_cv
from app.models import Application, StatusEvent
from app.timeutil import utcnow

FINISHED = ("Rejected", "Withdrawn", "Vacancy withdrawn", "Accepted")


def finished_at(application):
    """When the application reached its final status (latest status event, or when it was made)."""
    last = (db.session.query(db.func.max(StatusEvent.created_at))
            .filter(StatusEvent.application_id == application.id).scalar())
    return last or application.created_at


def purge_expired_cvs(now=None, days=None):
    """Delete CV copies of finished applications older than the retention period. Returns how many."""
    now = now or utcnow()
    days = current_app.config.get("CV_RETENTION_DAYS", 180) if days is None else days
    cutoff = now - timedelta(days=days)
    removed = 0
    for application in Application.query.filter(Application.status.in_(FINISHED),
                                                 Application.cv_removed_at.is_(None)).all():
        if finished_at(application) <= cutoff:
            remove_cv(application.cv_filename)          # only the application's own copy, never the profile CV
            application.cv_filename = None
            application.cv_removed_at = now
            removed += 1
    db.session.commit()
    return removed


def init_retention(app):
    @app.cli.command("purge-cvs")
    def purge_cvs_command():
        """Delete CVs of finished applications older than CV_RETENTION_DAYS."""
        click.echo(f"Removed {purge_expired_cvs()} expired CV(s).")

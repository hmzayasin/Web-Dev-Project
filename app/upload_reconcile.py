"""Safe clean-up of CV files nothing refers to (M).

Why orphans happen: a CV is moved into private storage BEFORE the database starts referring to it
(app/cv_files.py), so a crash, a lost database connection or a stale-upload rejection in between
leaves a file no record points to. A crash while staging leaves a .part file in .staging/.

What is safe to delete, and what never is:
  * only regular files whose names InRole itself gives CVs (user_<id>_<hex>.pdf / app_<id>_<hex>.docx ...)
    and .part files in .staging/ -- never .gitkeep, symlinks, folders or anything an operator put there;
  * never a file referenced by a user's profile CV or by an application's CV copy;
  * never a file younger than CV_ORPHAN_GRACE_HOURS (default 24): an upload still in progress, or one
    whose database update hasn't committed yet, always has a fresh file;
  * if the database can't be read, nothing is deleted at all.
It runs when the app starts and with:  flask --app run reconcile-uploads [--dry-run]
The report also lists referenced files that are MISSING from disk, e.g. after a partial restore.
"""
import time
from pathlib import Path

import click
from flask import current_app

from app import db
from app.cv_files import STAGING_DIR, STORED_NAME


def referenced_files():
    """Every CV filename the database points to."""
    from app.models import Application, User
    names = {name for (name,) in db.session.query(User.cv_filename).filter(User.cv_filename.isnot(None))}
    names |= {name for (name,) in db.session.query(Application.cv_filename)
              .filter(Application.cv_filename.isnot(None))}
    return names


def _old(path, cutoff):
    return path.stat().st_mtime < cutoff


def reconcile_uploads(grace_hours=None, dry_run=False, now=None):
    """Remove old unreferenced CV files. Returns a report dict; deletes nothing when dry_run is True."""
    folder = Path(current_app.config["UPLOAD_FOLDER"])
    hours = current_app.config.get("CV_ORPHAN_GRACE_HOURS", 24) if grace_hours is None else grace_hours
    cutoff = (now or time.time()) - hours * 3600
    referenced = referenced_files()             # raises if the database can't be read: delete nothing
    report = {"removed": [], "kept_referenced": 0, "kept_recent": 0, "ignored": 0,
              "missing": sorted(n for n in referenced if not (folder / n).is_file())}
    if not folder.is_dir():
        return report
    candidates = []
    for path in folder.iterdir():
        if path.is_symlink() or not path.is_file() or not STORED_NAME.match(path.name):
            report["ignored"] += 1 if path.name != STAGING_DIR else 0
            continue
        if path.name in referenced:
            report["kept_referenced"] += 1
        elif _old(path, cutoff):
            candidates.append(path)
        else:
            report["kept_recent"] += 1
    staging = folder / STAGING_DIR
    if staging.is_dir() and not staging.is_symlink():
        for path in staging.iterdir():
            if path.is_symlink() or not path.is_file() or not path.name.endswith(".part"):
                report["ignored"] += 1
            elif _old(path, cutoff):
                candidates.append(path)
            else:
                report["kept_recent"] += 1
    for path in candidates:
        if not dry_run:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                current_app.logger.exception("Unable to remove orphaned CV file %s", path)
                continue
        report["removed"].append(path.relative_to(folder).as_posix())   # "/" on every OS
    return report


def init_reconcile(app):
    @app.cli.command("reconcile-uploads")
    @click.option("--dry-run", is_flag=True, help="List what would be removed without deleting anything.")
    def reconcile_command(dry_run):
        """Remove old CV files that nothing refers to, and list referenced files that are missing."""
        report = reconcile_uploads(dry_run=dry_run)
        verb = "Would remove" if dry_run else "Removed"
        click.echo(f"{verb} {len(report['removed'])} orphaned file(s); kept {report['kept_referenced']} "
                   f"referenced and {report['kept_recent']} recent file(s).")
        for name in report["removed"]:
            click.echo(f"  {verb.lower()}: {name}")
        for name in report["missing"]:
            click.echo(f"  MISSING (referenced but not on disk): {name}")


def reconcile_on_startup(app):
    try:
        report = reconcile_uploads()
    except Exception:                            # never block start-up; never delete on a database error
        db.session.rollback()
        app.logger.exception("CV reconciliation skipped")
        return
    if report["removed"] or report["missing"]:
        app.logger.warning("CV reconciliation: removed %d orphaned file(s); %d referenced file(s) missing",
                           len(report["removed"]), len(report["missing"]))

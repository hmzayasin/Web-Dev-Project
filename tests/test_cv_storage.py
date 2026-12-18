"""CV storage: full-file validation, failed-upload clean-up, safe reconciliation, backup/restore."""
import os
import shutil
import sqlite3
import time
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app import create_app, cv_files, db
from app import main as main_module
from app.cv_files import STAGING_DIR, validate_cv_file
from app.models import Application, User, Vacancy
from app.upload_reconcile import reconcile_uploads

from .conftest import csrf, doc_file, docx_file, login, pdf_file, post

APPLICANT = "applicant@inrole.demo"
OLD = time.time() - 3 * 24 * 3600          # three days ago: older than the 24-hour grace period


def folder(app):
    return Path(app.config["UPLOAD_FOLDER"])


def stored_files(app):
    """Every file in private storage and in staging (ignoring the staging folder itself)."""
    root = folder(app)
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def upload(client, content, name):
    return post(client, "/profile", {"cv": (BytesIO(content), name)}, content_type="multipart/form-data",
                follow_redirects=True)


def profile_cv(app):
    with app.app_context():
        user = User.query.filter_by(email=APPLICANT).one()
        return user.cv_filename, user.cv_upload_version


@pytest.fixture
def with_cv(app, client):
    """The applicant already has a good CV: failures must leave it exactly as it is."""
    login(client, APPLICANT)
    assert "CV uploaded" in upload(client, pdf_file(b"GOOD CV"), "good.pdf").get_data(as_text=True)
    return profile_cv(app)[0]


# ---------------- full-file validation ----------------
def truncated_docx():
    return docx_file(b"x" * 400)[:-60]                     # cut through the ZIP's central directory


def corrupted_docx():
    data = bytearray(docx_file(b"y" * 300))
    data[60] ^= 0xFF                                       # flip a byte inside compressed data: CRC fails
    return bytes(data)


def zip_without_word_document():
    out = BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("notes.txt", "not a Word file")
    return out.getvalue()


GOOD = [(pdf_file(b"ok"), "pdf"), (docx_file(b"ok"), "docx"), (doc_file(b"ok"), "doc")]
BAD = [
    (pdf_file(b"cut off")[:-12], "pdf"),                   # PDF without its trailer: truncated
    (b"%PDF-1.4\n" + b"x" * 500, "pdf"),                    # header but no trailer
    (truncated_docx(), "docx"),
    (corrupted_docx(), "docx"),
    (zip_without_word_document(), "docx"),
    (doc_file(b"ok")[:-100], "doc"),                        # not a whole number of sectors
    (doc_file(b"ok")[:512], "doc"),                         # header only
    (b"", "pdf"),
]


@pytest.mark.parametrize("data,ext", GOOD)
def test_complete_documents_pass(tmp_path, data, ext):
    path = tmp_path / f"cv.{ext}"
    path.write_bytes(data)
    assert validate_cv_file(path, ext) is None


@pytest.mark.parametrize("data,ext", BAD)
def test_truncated_or_malformed_documents_fail(tmp_path, data, ext):
    path = tmp_path / f"cv.{ext}"
    path.write_bytes(data)
    assert "damaged or incomplete" in validate_cv_file(path, ext)


def test_docx_that_unpacks_to_too_much_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(cv_files, "DOCX_MAX_UNPACKED", 10)
    path = tmp_path / "cv.docx"
    path.write_bytes(docx_file(b"z" * 100))
    assert validate_cv_file(path, "docx") is not None


# ---------------- failed uploads leave nothing behind and keep the current CV ----------------
@pytest.mark.parametrize("data,ext", BAD[:-1])
def test_malformed_profile_upload_keeps_current_cv_and_leaves_no_files(app, client, with_cv, data, ext):
    before = stored_files(app)
    page = upload(client, data, f"new.{ext}").get_data(as_text=True)
    assert "damaged or incomplete" in page
    assert profile_cv(app)[0] == with_cv
    assert stored_files(app) == before                     # nothing staged or moved is left over


def test_database_failure_during_activation_cleans_up(app, client, with_cv, monkeypatch):
    before = stored_files(app)

    def broken(*args):
        raise SQLAlchemyError("database went away")
    monkeypatch.setattr(main_module, "_activate_cv_upload", broken)
    page = upload(client, pdf_file(b"NEW CV"), "new.pdf").get_data(as_text=True)
    assert "could not be saved" in page
    assert profile_cv(app)[0] == with_cv and stored_files(app) == before


def test_disk_failure_while_moving_into_place_cleans_up(app, client, with_cv, monkeypatch):
    before = stored_files(app)

    def full_disk(*args):
        raise OSError("No space left on device")
    monkeypatch.setattr(cv_files.os, "replace", full_disk)
    page = upload(client, pdf_file(b"NEW CV"), "new.pdf").get_data(as_text=True)
    assert "could not be saved" in page
    assert profile_cv(app)[0] == with_cv and stored_files(app) == before


def test_stale_upload_is_discarded_and_cleaned_up(app, client, with_cv, monkeypatch):
    """The generation check still wins over an older upload, and the loser's file is removed."""
    before = stored_files(app)
    real_reserve = main_module._reserve_cv_upload

    def newer_upload_started_meanwhile(user_id):
        generation = real_reserve(user_id)
        real_reserve(user_id)                               # someone else reserved a newer generation
        return generation
    monkeypatch.setattr(main_module, "_reserve_cv_upload", newer_upload_started_meanwhile)
    page = upload(client, pdf_file(b"OLDER CV"), "old.pdf").get_data(as_text=True)
    assert "older upload was discarded" in page
    assert profile_cv(app)[0] == with_cv and stored_files(app) == before


def test_good_upload_replaces_cv_and_removes_the_old_file(app, client, with_cv):
    upload(client, docx_file(b"NEWER"), "newer.docx")
    new_name, _ = profile_cv(app)
    assert new_name != with_cv and new_name.endswith(".docx")
    assert stored_files(app) == [new_name]                 # old CV deleted, staging empty


def test_malformed_application_upload_creates_no_application_and_no_file(app, client):
    with app.app_context():
        vid = Vacancy.query.filter_by(title="Junior Data Analyst").one().id
    login(client, APPLICANT)
    before = stored_files(app)
    page = post(client, f"/jobs/{vid}/apply", {"cv_choice": "upload", "cv": (BytesIO(truncated_docx()), "cv.docx")},
                content_type="multipart/form-data", follow_redirects=True).get_data(as_text=True)
    assert "damaged or incomplete" in page
    with app.app_context():
        user = User.query.filter_by(email=APPLICANT).one()
        assert Application.query.filter_by(vacancy_id=vid, applicant_id=user.id).count() == 0
    assert stored_files(app) == before


# ---------------- reconciliation ----------------
def make(path, data=b"x", mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


def reference(app, profile=None, application=None):
    with app.app_context():
        if profile:
            User.query.filter_by(email=APPLICANT).one().cv_filename = profile
        if application:
            Application.query.first().cv_filename = application
        db.session.commit()


HEX = "0123456789abcdef0123456789abcdef"


def test_reconcile_removes_only_old_unreferenced_files(app):
    root = folder(app)
    referenced_profile = make(root / f"user_1_{HEX}.pdf")
    referenced_copy = make(root / f"app_1_{HEX}.docx")
    orphan = make(root / f"user_9_{HEX}.pdf")                        # crash after the move, before commit
    recent = make(root / f"app_9_{HEX}.pdf", mtime=time.time())     # upload still finishing
    stale_part = make(root / STAGING_DIR / f"{HEX}.pdf.part")        # crash while staging
    live_part = make(root / STAGING_DIR / f"{'f' * 32}.pdf.part", mtime=time.time())
    operator_file = make(root / "notes.txt")                         # not a CV name: never touched
    reference(app, profile=referenced_profile.name, application=referenced_copy.name)
    with app.app_context():
        report = reconcile_uploads()
    assert sorted(report["removed"]) == sorted([orphan.name, f"{STAGING_DIR}/{stale_part.name}"])
    for kept in (referenced_profile, referenced_copy, recent, live_part, operator_file, root / ".gitkeep"):
        assert kept.exists() or kept.name == ".gitkeep", kept
    assert not orphan.exists() and not stale_part.exists()


def test_reconcile_dry_run_deletes_nothing(app):
    orphan = make(folder(app) / f"user_9_{HEX}.pdf")
    with app.app_context():
        report = reconcile_uploads(dry_run=True)
    assert report["removed"] == [orphan.name] and orphan.exists()


def test_reconcile_never_follows_symlinks(app, tmp_path):
    outside = make(tmp_path / "outside" / "precious.pdf")
    link = folder(app) / f"user_9_{HEX}.pdf"
    try:
        link.symlink_to(outside)
    except OSError:                      # Windows only allows symlinks with Developer Mode or admin rights
        pytest.skip("this account can't create symbolic links")
    with app.app_context():
        reconcile_uploads()
    assert link.is_symlink() and outside.exists()


def test_reconcile_deletes_nothing_if_the_database_cannot_be_read(app, monkeypatch):
    orphan = make(folder(app) / f"user_9_{HEX}.pdf")
    import app.upload_reconcile as reconcile_module

    def unreadable():
        raise SQLAlchemyError("locked")
    monkeypatch.setattr(reconcile_module, "referenced_files", unreadable)
    with app.app_context(), pytest.raises(SQLAlchemyError):
        reconcile_uploads()
    assert orphan.exists()


def test_reconcile_does_not_disturb_an_upload_in_progress(app, client, monkeypatch):
    """Reconciliation runs while an upload sits between 'moved into place' and 'database updated'."""
    login(client, APPLICANT)
    real_activate, seen = main_module._activate_cv_upload, {}

    def reconcile_mid_upload(user_id, generation, filename):
        with app.app_context():
            seen["report"] = reconcile_uploads()
        seen["file_still_there"] = (folder(app) / filename).exists()
        return real_activate(user_id, generation, filename)
    monkeypatch.setattr(main_module, "_activate_cv_upload", reconcile_mid_upload)
    upload(client, pdf_file(b"IN PROGRESS"), "cv.pdf")
    assert seen["file_still_there"] and seen["report"]["removed"] == []
    name, _ = profile_cv(app)
    assert (folder(app) / name).read_bytes() == pdf_file(b"IN PROGRESS")


def test_reconcile_reports_referenced_files_missing_from_disk(app):
    reference(app, profile=f"user_1_{HEX}.pdf")
    with app.app_context():
        assert f"user_1_{HEX}.pdf" in reconcile_uploads(dry_run=True)["missing"]


def test_reconcile_command(app):
    make(folder(app) / f"user_9_{HEX}.pdf")
    result = app.test_cli_runner().invoke(args=["reconcile-uploads", "--dry-run"])
    assert "Would remove 1 orphaned file(s)" in result.output


# ---------------- backup and restore ----------------
def test_backup_and_restore_keeps_cvs_downloadable(tmp_path):
    """Back up the database (online SQLite backup) and private storage together, restore both elsewhere,
    and check the restored site serves the same CV with nothing missing."""
    live_db, live_files = tmp_path / "live.db", tmp_path / "live_uploads"
    live = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{live_db}",
                       "UPLOAD_FOLDER": str(live_files)})
    client = live.test_client()
    login(client, APPLICANT)
    upload(client, pdf_file(b"BACKED UP CV"), "cv.pdf")
    with live.app_context():
        uid = User.query.filter_by(email=APPLICANT).one().id
        missing_before = reconcile_uploads(dry_run=True)["missing"]    # seeded demo CVs have no file
        db.engine.dispose()

    backup_db, backup_files = tmp_path / "backup.db", tmp_path / "backup_uploads"
    with sqlite3.connect(live_db) as source, sqlite3.connect(backup_db) as target:
        source.backup(target)                                   # consistent copy even while the site runs
    shutil.copytree(live_files, backup_files)                   # then copy the files it refers to

    restored = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{backup_db}",
                           "UPLOAD_FOLDER": str(backup_files)})
    client = restored.test_client()
    login(client, APPLICANT)
    response = client.get(f"/private-cv/{uid}")
    assert response.status_code == 200 and response.data == pdf_file(b"BACKED UP CV")
    with restored.app_context():
        assert reconcile_uploads(dry_run=True)["missing"] == missing_before   # the restore lost nothing
        db.engine.dispose()

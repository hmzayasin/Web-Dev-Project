"""Private CV files (R8): naming, validation and copies made for each application.

Every application keeps its OWN copy of the CV it was sent with, so:
  * an applicant can send a different, tailored CV to different jobs, and
  * replacing the profile CV later never changes what an employer already received.
Files live in UPLOAD_FOLDER (private_uploads/), never in the public static folder.
"""
import shutil
from pathlib import Path
from uuid import uuid4

from flask import current_app
from werkzeug.utils import secure_filename

ALLOWED_CV_EXTENSIONS = {"pdf", "doc", "docx"}


def _folder():
    return Path(current_app.config["UPLOAD_FOLDER"])


def is_safe_name(filename):
    return bool(filename) and Path(filename).name == filename


def cv_extension(filename):
    """'My CV.PDF' -> 'pdf'; returns None for a missing or disallowed type."""
    name = secure_filename(filename or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext if ext in ALLOWED_CV_EXTENSIONS else None


def cv_exists(filename):
    return is_safe_name(filename) and (_folder() / filename).is_file()


def save_application_cv(file_storage, user_id):
    """Store an uploaded CV for one application. Returns the stored name (or None if the type is not allowed)."""
    ext = cv_extension(file_storage.filename)
    if ext is None:
        return None
    stored = f"app_{user_id}_{uuid4().hex}.{ext}"
    file_storage.save(_folder() / stored)
    return stored


def copy_profile_cv(profile_filename, user_id):
    """Copy the applicant's current profile CV so this application keeps it even if the profile CV changes."""
    if not cv_exists(profile_filename):
        return None
    ext = profile_filename.rsplit(".", 1)[-1].lower() if "." in profile_filename else "pdf"
    stored = f"app_{user_id}_{uuid4().hex}.{ext}"
    shutil.copyfile(_folder() / profile_filename, _folder() / stored)
    return stored


def remove_cv(filename):
    if not is_safe_name(filename):
        return
    try:
        (_folder() / filename).unlink(missing_ok=True)
    except OSError:
        current_app.logger.exception("Unable to remove CV file %s", filename)

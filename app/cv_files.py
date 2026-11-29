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
# The first bytes ("magic numbers") every real file of that type starts with. Checking them stops
# e.g. a program renamed to cv.pdf from being stored and passed on to employers.
CV_SIGNATURES = {
    "pdf": (b"%PDF-",),
    "docx": (b"PK\x03\x04",),                          # DOCX is a ZIP archive
    "doc": (b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1",),   # old Word files use the OLE format
}


def _folder():
    return Path(current_app.config["UPLOAD_FOLDER"])


def is_safe_name(filename):
    return bool(filename) and Path(filename).name == filename


def cv_extension(filename):
    """'My CV.PDF' -> 'pdf'; returns None for a missing or disallowed type."""
    name = secure_filename(filename or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext if ext in ALLOWED_CV_EXTENSIONS else None


def has_expected_content(file_storage, ext):
    """Peek at the start of the upload without consuming it."""
    stream = file_storage.stream
    start = stream.tell()
    head = stream.read(8)
    stream.seek(start)
    return any(head.startswith(signature) for signature in CV_SIGNATURES[ext])


def validate_cv_upload(file_storage):
    """Return (extension, None) for an acceptable CV, or (None, message) explaining what is wrong."""
    ext = cv_extension(file_storage.filename)
    if ext is None:
        return None, "Upload a PDF, DOC or DOCX file."
    if not has_expected_content(file_storage, ext):
        return None, f"That file isn't a valid {ext.upper()} document. Please check the file and try again."
    return ext, None


def cv_exists(filename):
    return is_safe_name(filename) and (_folder() / filename).is_file()


def save_application_cv(file_storage, user_id):
    """Store an uploaded CV for one application. Returns the stored name, or None if the file is not acceptable."""
    ext, error = validate_cv_upload(file_storage)
    if error:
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

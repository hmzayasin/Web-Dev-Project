"""Private CV files (R8): naming, validation, staging and copies made for each application.

Every application keeps its OWN copy of the CV it was sent with, so:
  * an applicant can send a different, tailored CV to different jobs, and
  * replacing the profile CV later never changes what an employer already received.
Files live in UPLOAD_FOLDER (private_uploads/), never in the public static folder.

How a CV is stored (M): stage -> validate the WHOLE file -> move into place -> point the database at it.
  1. The upload is written to UPLOAD_FOLDER/.staging/<random>.part and flushed to disk.
  2. The whole staged file is checked, not just its name and first bytes: a PDF must end with its
     trailer (%%EOF), a DOCX must be a complete ZIP whose every entry passes its CRC check and that
     holds a Word document, a DOC must be a complete OLE file. Truncated or damaged files are refused.
  3. Only a valid file is moved (atomically, os.replace) to its final private name.
  4. Only then does the database start referring to it. If anything fails before that point the
     staged/moved file is deleted and the applicant's current CV is untouched.
A crash between steps leaves at worst an UNREFERENCED file; app/upload_reconcile.py removes those
once they are old enough that no upload can still be in progress.
"""
import os
import re
import shutil
import zipfile
import zlib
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


STAGING_DIR = ".staging"
# Names InRole gives stored CVs. Reconciliation only ever deletes files with these names.
STORED_NAME = re.compile(r"^(user|app)_\d+_[0-9a-f]{32}\.(pdf|doc|docx)$")
DAMAGED = ("That {kind} file looks damaged or incomplete (it may not have finished saving or uploading). "
           "Please open it to check it, save it again and re-upload it.")
DOCX_MAX_ENTRIES = 2000
DOCX_MAX_UNPACKED = 50 * 1024 * 1024        # stops "zip bombs" that expand to gigabytes


def _folder():
    return Path(current_app.config["UPLOAD_FOLDER"])


def staging_folder():
    folder = _folder() / STAGING_DIR
    folder.mkdir(parents=True, exist_ok=True)
    return folder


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


# ---------------- full-file validation ----------------
def _pdf_problem(path):
    size = path.stat().st_size
    with open(path, "rb") as handle:
        head = handle.read(1024)
        handle.seek(max(0, size - 2048))
        tail = handle.read()
    if not head.startswith(b"%PDF-"):
        return True
    # A complete PDF ends with "startxref <offset> %%EOF"; a cut-off download or upload doesn't.
    return not (tail.rstrip().endswith(b"%%EOF") and b"startxref" in tail)


def _docx_problem(path):
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > DOCX_MAX_ENTRIES or sum(e.file_size for e in entries) > DOCX_MAX_UNPACKED:
                return True
            names = {e.filename for e in entries}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                return True                          # a ZIP, but not a Word document
            return archive.testzip() is not None     # reads every entry and checks its CRC
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError, RuntimeError,
            NotImplementedError, ValueError, zlib.error):
        return True


def _doc_problem(path):
    size = path.stat().st_size
    with open(path, "rb") as handle:
        head = handle.read(512)
    if len(head) < 512 or not head.startswith(CV_SIGNATURES["doc"][0]) or head[28:30] != b"\xFE\xFF":
        return True
    shift = int.from_bytes(head[30:32], "little")
    if shift not in (9, 12):
        return True
    sector = 1 << shift
    # An OLE file is a whole number of sectors (header + at least two); a truncated one isn't.
    return size % sector != 0 or size < 3 * sector


_CHECKS = {"pdf": _pdf_problem, "docx": _docx_problem, "doc": _doc_problem}


def validate_cv_file(path, ext):
    """Check a whole stored file. Returns None if it is a complete document, otherwise a message."""
    try:
        if path.stat().st_size == 0 or _CHECKS[ext](path):
            return DAMAGED.format(kind=ext.upper())
    except OSError:
        return DAMAGED.format(kind=ext.upper())
    return None


# ---------------- stage -> validate -> move into place ----------------
def discard(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        current_app.logger.exception("Unable to remove CV file %s", path)


def _stage(file_storage, ext):
    staged = staging_folder() / f"{uuid4().hex}.{ext}.part"
    try:
        file_storage.save(staged)
        with open(staged, "rb+") as handle:
            os.fsync(handle.fileno())           # really on disk before we decide anything
    except BaseException:
        discard(staged)
        raise
    return staged


def store_cv(file_storage, user_id, prefix):
    """Stage, fully validate and move an upload into private storage.

    Returns (stored filename, None) or (None, message). Nothing is left behind on failure, and the
    database is not touched here: the caller only starts referring to the file once it is in place.
    Raises OSError if the disk fails (the staged file is removed first)."""
    ext, error = validate_cv_upload(file_storage)        # cheap name + header check first
    if error:
        return None, error
    staged = _stage(file_storage, ext)
    try:
        error = validate_cv_file(staged, ext)
        if error:
            return None, error
        stored = f"{prefix}_{user_id}_{uuid4().hex}.{ext}"
        os.replace(staged, _folder() / stored)          # atomic: the final name is never half-written
        return stored, None
    finally:
        discard(staged)                                  # no-op once it has been moved


def cv_exists(filename):
    return is_safe_name(filename) and (_folder() / filename).is_file()


def save_application_cv(file_storage, user_id):
    """Store an uploaded CV for one application. Returns (stored name, None) or (None, message)."""
    return store_cv(file_storage, user_id, "app")


def copy_profile_cv(profile_filename, user_id):
    """Copy the applicant's current profile CV so this application keeps it even if the profile CV changes."""
    if not cv_exists(profile_filename):
        return None
    ext = profile_filename.rsplit(".", 1)[-1].lower() if "." in profile_filename else "pdf"
    stored = f"app_{user_id}_{uuid4().hex}.{ext}"
    staged = staging_folder() / f"{uuid4().hex}.{ext}.part"
    try:
        shutil.copyfile(_folder() / profile_filename, staged)   # copy beside, then move into place
        os.replace(staged, _folder() / stored)
    finally:
        discard(staged)
    return stored


def remove_cv(filename):
    if not is_safe_name(filename):
        return
    try:
        (_folder() / filename).unlink(missing_ok=True)
    except OSError:
        current_app.logger.exception("Unable to remove CV file %s", filename)

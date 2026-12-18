"""Idempotent vacancy creation (J; M reviewed the shared retry behaviour).

Problem: a recruiter submits "Create vacancy", the server saves it, but the response is lost
(dropped connection, timeout, closed laptop). The browser or the recruiter then retries, and
without protection a second, duplicate vacancy is created. The version check used for edits
can't help here, because a new vacancy has no version yet.

Fix: every create request carries an idempotency key, a random id the server puts in the form
when the page is shown (or a client sends in the "Idempotency-Key" header). The server records
(recruiter, key) -> (fingerprint of the request, vacancy created) in the SAME transaction as the
vacancy, under a UNIQUE constraint, so:

  * same key, same details  -> nothing new is created; the original vacancy is returned (replay);
  * same key, other details -> 409 Conflict: the key was already used for a different vacancy;
  * new key                 -> a normal create.

Two retries arriving at the same moment both try to insert the record; the database lets exactly
one win, and the other is answered as a replay. Keys are scoped to the recruiter, so one person's
key can never return or block another person's vacancy, and are kept for KEY_LIFETIME.
"""
import hashlib
import json
import re
from datetime import timedelta
from uuid import uuid4

from app import db
from app.timeutil import utcnow

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
KEY_LIFETIME = timedelta(days=7)
FINGERPRINT_FIELDS = ("title", "location", "job_type", "description", "closing_date")


class VacancyCreateRequest(db.Model):
    __tablename__ = "vacancy_create_request"
    __table_args__ = (db.UniqueConstraint("user_id", "key", name="uq_vacancy_create_key"),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    key = db.Column(db.String(100), nullable=False)
    fingerprint = db.Column(db.String(64), nullable=False)
    vacancy_id = db.Column(db.Integer, db.ForeignKey("vacancy.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    vacancy = db.relationship("Vacancy")


def new_key():
    return uuid4().hex


def read_key(request):
    """Return (key or None, error message or None). The header wins over the form field."""
    key = (request.headers.get("Idempotency-Key") or request.form.get("idempotency_key") or "").strip()
    if not key:
        return None, None
    if not KEY_PATTERN.match(key):
        return None, "The form's request id is invalid. Reload the page and try again."
    return key, None


def fingerprint(clean, action):
    """A stable hash of what the recruiter asked for, after validation (so spacing doesn't matter)."""
    data = {field: clean.get(field) for field in FINGERPRINT_FIELDS}
    data["closing_date"] = data["closing_date"].isoformat() if data["closing_date"] else None
    data["action"] = action
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def find(user_id, key):
    """The live record for this recruiter's key, ignoring (and clearing) expired ones."""
    VacancyCreateRequest.query.filter(VacancyCreateRequest.created_at < utcnow() - KEY_LIFETIME).delete()
    return VacancyCreateRequest.query.filter_by(user_id=user_id, key=key).first()

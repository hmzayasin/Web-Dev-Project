import pytest

from app import create_app


@pytest.fixture
def app(tmp_path):
    # in-memory SQLite; create_app() seeds the demo employers, users and vacancies
    return create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://",
                       "UPLOAD_FOLDER": str(tmp_path)})


@pytest.fixture
def client(app):
    return app.test_client()


def login(client, email, password="InRole123!"):
    return client.post("/auth/login", data={"email": email, "password": password, "csrf_token": csrf(client)},
                       follow_redirects=True)


def logout(client):
    """Log out is POST-only (with a CSRF token), so tests can't just GET /auth/logout."""
    return post(client, "/auth/logout")


def csrf(client):
    """Put a known CSRF token in the session and return it for use in form posts."""
    with client.session_transaction() as session:
        session["_csrf_token"] = "test-token"
    return "test-token"


def post(client, url, data=None, **kw):
    data = dict(data or {})
    data["csrf_token"] = csrf(client)
    return client.post(url, data=data, **kw)


# ---- minimal but COMPLETE documents for upload tests (uploads are now fully validated) ----
def pdf_file(text=b"CV"):
    return b"%PDF-1.4\n" + text + b"\nstartxref\n0\n%%EOF\n"


def docx_file(text=b"CV"):
    import zipfile
    from io import BytesIO
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in (("[Content_Types].xml", b"<Types/>"), ("word/document.xml", b"<w:document>" + text + b"</w:document>")):
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), body)   # fixed time: same bytes every call
    return out.getvalue()


def doc_file(text=b"CV"):
    header = (b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1" + b"\x00" * 16 + b"\x3E\x00\x03\x00" + b"\xFE\xFF" + b"\x09\x00")
    header += b"\x00" * (512 - len(header))
    body = text + b"\x00" * (1024 - len(text))           # two 512-byte sectors
    return header + body

# InRole: job recruitment website

COMP3019J team project (Team Clovers). InRole connects employers that advertise vacancies with applicants, and gives employer staff and administrators the tools to keep decisions consistent and listings trustworthy.

Built with Flask, Flask-SQLAlchemy (SQLite), Flask-Login and Jinja templates, with plain JavaScript for live filtering. Tests use pytest.

## Run it (Windows PowerShell)
```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
py run.py
```
Open http://127.0.0.1:5000. If PowerShell blocks `Activate.ps1`, run `Set-ExecutionPolicy -Scope Process Bypass` first.

On macOS or Linux, use `python3 -m venv .venv` and `source .venv/bin/activate`.

## Run the tests
```powershell
py -m pytest
```
Each test builds a fresh in-memory database, so your demo data is not touched.

## Demo accounts
All demo accounts use the password `InRole123!`.

| Role | Email | Notes |
|---|---|---|
| Applicant | applicant@inrole.demo | Has applied to "Frontend Developer Intern" |
| Recruiter | recruiter@inrole.demo | Northstar Technologies (verified) |
| Reviewer | reviewer@inrole.demo | Northstar Technologies, read-only plus feedback |
| Administrator | admin@inrole.demo | Moderation queue |
| Recruiter (unverified) | pending.recruiter@inrole.demo | Harbour Digital: can draft but not publish |
| Applicants | candidate01@inrole.demo to candidate14@inrole.demo | Applications in every stage |

## Resetting the database
The database is `instance/inrole.db` and is created and seeded on first run. `app/schema_migrations.py` adds new columns to an older database automatically. If something still looks wrong after pulling, stop the server and delete the file:
```powershell
Remove-Item instance\inrole.db
```

## Included
- InRole logo and matching navy / blue / teal visual identity.
- Homepage banner, search bar, feature sections and sample job cards.
- Job search and vacancy detail pages.
- Register, log in and log out.
- Four role-specific dashboards and role-restricted applicant profile.
- Applicant CV upload (PDF, DOC or DOCX; 5 MB max) into `private_uploads/`, outside public static files.
- CV-backed applications with duplicate and vacancy-closing validation, applicant status timelines, recruiter status updates, and applicant withdrawal. Applicants can accept one offer; accepting it withdraws their other active applications.
- The local demo enables `DEMO_MODE` by default, which adds an **Undo acceptance (demo)** action to reset an accepted offer and restore applications withdrawn by that acceptance. Set `DEMO_MODE=0` to disable this demonstration-only action; production mode disables it by default.
- A withdrawn application may be reopened and submitted again while the vacancy is still accepting applications.
- Application and status-event records alongside the SQLite User, Employer, Vacancy and Application models.

## Moderation status behavior
- Hiding a vacancy stores its current status; restoring it returns to that status. Legacy hidden vacancies without a saved status restore as closed.
- Suspending an employer hides only its open and closed vacancies. Unsuspending restores those vacancies to their saved statuses; drafts and vacancies already hidden individually remain unchanged.
- Vacancies hidden by employer suspensions made before this update have no saved origin status, so they remain hidden after unsuspension and must be restored by an administrator.

## Important prototype limits
This is a **rough working prototype**, not a production recruitment platform. The demo supports the foundation, vacancy management, CV-backed applications, applicant timelines, recruiter status updates, reviewer feedback, reporting and administrator moderation, plus interview booking, private messaging, reviewer assignment, email notifications, password reset and applicant offer acceptance (one accepted offer per applicant).

The demo uses session-backed CSRF tokens, including for JSON status updates. For production, strengthen secret management and add operational controls such as rate limiting and audit retention. CV access is restricted to the applicant, an administrator, or recruiter/reviewer staff belonging to the application's vacancy owner.

## Structure
- `app/auth.py` — registration and login
- `app/main.py` — homepage, jobs, dashboards, applications, status updates, withdrawal and CV routes
- `app/application_rules.py` — allowed application status transitions
- `app/models.py` — User, Employer, Vacancy, Application and StatusEvent
- `app/templates/` — Jinja pages
- `app/static/css/style.css` — brand styling
- `app/static/js/main.js` — small UI enhancement
- `tests/test_applications.py` — application workflow tests
- `private_uploads/` — private CV storage

## Features and owners
| Area | Owner | Features |
|---|---|---|
| Accounts, security, foundation | M | F1 register / log in / log out, F2 role-based access, F3 profile and private CV (R8), CSRF, layout, error pages, tests |
| Vacancies and applicant lists | J | F4 manage vacancies (R1, R2, R6), F5 search and live filter, F6 vacancy detail, F9 applicant list, optimistic locking |
| Applications and status | H | F7 apply, F8 applicant timeline, F10 status updates, F14 withdraw |
| Review and moderation | S | F15 reviewer feedback, F11 reports, F12 moderation queue, F13 removal handling, F16 decision templates |

## Dates, times and deadlines
- Times are stored in UTC and shown in one application timezone, `APP_TIMEZONE` in `config.py` (default `Asia/Shanghai`). Change it with the `APP_TIMEZONE` environment variable, for example `$env:APP_TIMEZONE = "Europe/Dublin"`.
- Closing dates are calendar dates in that timezone: applications close at 23:59 on the closing date.
- Windows needs the `tzdata` package for timezones; it is in `requirements.txt`, so run `pip install -r requirements.txt` again after pulling.
- Use the helpers in `app/timeutil.py` (`utcnow()`, `local_today()`) and the `|local` template filter, e.g. `{{ application.created_at|local('%d %b %Y, %H:%M') }}`. Don't use `datetime.utcnow()` or `date.today()` directly.

## Interviews, messages, reviewers and email
- **Interview booking (F17, R7):** recruiters add interview times on a vacancy's **Interview calendar** (from the applicant list). Applicants at the Interview stage pick a free time from a month calendar on their dashboard, and can move or cancel it until `INTERVIEW_CANCEL_HOURS` (2) before it starts. A time can only be booked once (enforced in the database), and a rejected or withdrawn applicant's future time is freed automatically.
- **Private messages (F18, R9):** each application has one conversation between the applicant and the employer's recruiters, linked from the dashboard and the applicant list. It becomes read-only when the application is closed.
- **Reviewer assignment (F19):** recruiters ask reviewers to review applicants (**Assign reviewers** on the applicant list); reviewers see them under **Assigned**.
- **Email (F21):** status changes, new applications, withdrawals, removed vacancies, interview bookings, messages, invites and password resets all send email. Emails are stored in the database first, and admins can read them on the **Outbox** page. To really send them, set these environment variables before `py run.py`, e.g. for Gmail with an app password:
  ```powershell
  $env:MAIL_SERVER = "smtp.gmail.com"; $env:MAIL_PORT = "587"
  $env:MAIL_USERNAME = "you@gmail.com"; $env:MAIL_PASSWORD = "your-app-password"
  $env:MAIL_FROM = "InRole <you@gmail.com>"
  ```
  Pending emails can also be sent with `flask --app run send-emails`.
  Workers atomically lease pending rows before sending; a crashed worker's claim becomes retryable after `MAIL_LEASE_SECONDS` (300 seconds by default). Delivery uses **at-least-once retry semantics**, capped at five attempts, so eventual delivery is not guaranteed. SMTP cannot provide exactly-once delivery: if the server accepts a message and the process crashes before recording it as sent, a retry may deliver a duplicate. Plain SMTP has no idempotency-key API, so every attempt for the same outbox row carries the same `Message-ID` (`<outbox-ID@domain>`) and an `X-InRole-Outbox-Id` header, which lets mail servers and clients recognise a duplicate. If an API-based provider with idempotency support is adopted, use that same key.
- **Forgot password:** the log-in page links to a reset form. Without a mail server, open the reset email from the admin Outbox page during a demo.

## Security rules every page follows
- **Roles:** use `@role_required("recruiter", ...)` from `app/main.py` on any route that is limited to certain roles. It sends anonymous users to log in and returns 403 for the wrong role.
- **CSRF:** every POST, PUT, PATCH and DELETE request is checked (`app/csrf.py`). In a form, add:
  ```html
  <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
  ```
  For JavaScript `fetch()` calls, send the header `X-CSRFToken` with the value of `<meta name="csrf-token">`:
  ```js
  fetch(url, {method: "POST", headers: {"X-CSRFToken": document.querySelector('meta[name="csrf-token"]').content}, ...})
  ```
  In tests, use the `post()`, `login()` and `logout()` helpers from `tests/conftest.py`; they add the token for you.
- **Log out** is POST-only. Use the button in the header, or `logout(client)` in tests.
- **Private CVs (R8)** are stored in `private_uploads/`, outside the public `static` folder. `/private-cv/<id>` only serves the profile CV to its owner and admins. Employers get the CV sent with each application through `/applications/<id>/cv`.
- **CV uploads are staged and fully checked:** a CV is written to `private_uploads/.staging/`, checked as a whole file (PDF trailer, DOCX ZIP integrity, DOC sector layout), then moved into place, and only then does the database point to it. A failed or damaged upload leaves the current CV unchanged and no file behind (`app/cv_files.py`).
- **Orphaned files:** CV files nothing refers to (left by a crash mid-upload) are removed once they are older than `CV_ORPHAN_GRACE_HOURS` (24). Referenced and recent files are never touched. This runs at start-up, or by hand with `flask --app run reconcile-uploads --dry-run` (`app/upload_reconcile.py`).
- **CV retention:** CVs sent with finished applications (rejected or withdrawn) are deleted `CV_RETENTION_DAYS` (180) days after they finished. This runs when the app starts, or by hand with `flask --app run purge-cvs`.
- **No duplicate vacancies on retry:** every New vacancy form carries an idempotency key (or send an `Idempotency-Key` header). Re-sending the same request returns the original vacancy instead of creating another; reusing a key with different details returns 409 Conflict (`app/idempotency.py`). Edits keep their version check.
- **Log-in limits:** after 5 failed log-ins for one email (or 20 from one network address) within 15 minutes, log-in is paused until the window passes (`app/login_guard.py`).
- **Staff invites:** recruiters invite colleagues from the **Team** page. Invite links are signed, single use, expire after 7 days and can be cancelled; they only create recruiter or reviewer accounts for that employer.
- **Account settings:** everyone can change their name and password from the **Account** page (click your name in the header). Applicants can delete their account, which withdraws active applications, deletes their CVs and anonymises the record.
- **Passwords** are stored as salted hashes (Werkzeug), never as plain text.
- **Secret key:** set the `SECRET_KEY` environment variable for any shared or deployed copy. The built-in key is for local demos only.

## Deployment: private storage and backups
CVs are personal data, and the database only stores their file names, so **the database and `private_uploads/` are one dataset**: keep, back up and restore them together.

**Storage**
- Set `UPLOAD_FOLDER` to a **persistent** volume (for example a mounted disk at `/srv/inrole/private_uploads`). Never use a container's temporary filesystem: CVs would vanish on every redeploy while the database still points to them.
- It must be outside `app/static/` and any web-server document root. CVs are only served through `/private-cv/<id>` and `/applications/<id>/cv`, which check permissions (R8).
- Only the app's user should be able to read it (for example `chmod 700`). The `.staging/` folder inside it must be on the **same** disk, so moving a checked file into place is atomic.
- Run one shared `UPLOAD_FOLDER` for all app processes; reconciliation's 24-hour grace period keeps it safe while several processes upload.

**Backup** (daily, and before every upgrade)
1. Back up the database first, with SQLite's online backup so it is consistent while the site runs:
   `sqlite3 instance/inrole.db ".backup backups/inrole-YYYY-MM-DD.db"`
2. Then copy `UPLOAD_FOLDER` (excluding `.staging/`). Copying files after the database means every file the backup's database refers to is in the copy; extra files are harmless and are tidied by reconciliation.
3. Keep backups encrypted and for no longer than the CV retention period (180 days), since they contain CVs.

**Restore**
1. Stop the app, put the database backup and the matching upload folder in place, and start the app.
2. Run `flask --app run reconcile-uploads --dry-run`. Lines marked `MISSING` are CVs the database refers to that weren't restored; expect none apart from the demo seed's placeholder CVs.
3. The restore is tested: `tests/test_cv_storage.py::test_backup_and_restore_keeps_cvs_downloadable` backs up a running site this way, restores it elsewhere and downloads the same CV.


```
app/
  __init__.py          create_app(), blueprints, demo seed
  models.py            User, Employer, Vacancy, Application, Report, ReviewerFeedback, ...
  auth.py              F1 accounts (M)
  main.py              home, jobs, vacancy detail, dashboard, profile and CVs, error pages
  vacancies.py         F4 and F9 (J);  vacancy_rules.py holds the vacancy business rules
  moderation.py        F11, F12, F13, F15, F16 (S)
  csrf.py              CSRF protection for every form
  schema_migrations.py adds new columns to older databases
  seed_vacancies.py    extra demo data
  templates/  static/
private_uploads/       CV files (never committed)
tests/                 pytest suite
```

## Working rules
One branch per feature, small commits with clear messages, and a pull request reviewed by a teammate before merging into `main`. `main` must always run and pass `py -m pytest`.

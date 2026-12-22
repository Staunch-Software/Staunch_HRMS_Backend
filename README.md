# Staunch Payroll — Backend (Phase 1)

FastAPI + SQLAlchemy + PostgreSQL backend for the Staunch Payroll frontend.
Phase 1 covers: auth, employees + bank accounts, departments/designations/
work-locations, salary components, pay schedules, and a dashboard summary
endpoint. Salary structure assignment, the calc engine, Excel upload, and
the ICICI bank file are later phases (see the project plan).

## Setup

```bash
cd backend
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env   # then edit .env if you need non-default values
python scripts/generate_encryption_key.py   # put the printed key in .env as FIELD_ENCRYPTION_KEY
```

`FIELD_ENCRYPTION_KEY` encrypts Aadhaar, PAN and bank account numbers in the
database. Each database needs its own key, set **before** running the
migrations. Back it up: without it the encrypted values can't be read. A copy
of someone else's database only works with their key.

### Updating after a pull

Whenever you pull new code, bring your database up to date before starting
the server; otherwise you get errors such as `column admin_users.role does
not exist` or `relation "attendance_sync_runs" does not exist`:

```bash
pip install -r requirements.txt
alembic upgrade head
alembic current          # must show the single "(head)" revision
python -m app.db.seed.seed_all
```

Back up your database first (`pg_dump -Fc`) if it holds data you care about.

### Database

This project uses **PostgreSQL**. Install it locally (or point at an existing
server), create a dedicated database and a scoped app user for it (don't use
the `postgres` superuser for the app itself), then set `DATABASE_URL` in
`.env`:

```sql
CREATE USER hrms_app WITH PASSWORD 'change-me';
CREATE DATABASE staunch_hrms OWNER hrms_app;
```

```
DATABASE_URL=postgresql+psycopg2://hrms_app:change-me@localhost:5432/staunch_hrms
```

SQLite is no longer used for the real application database — only the test
suite uses an in-memory SQLite DB for speed/isolation (see Testing below),
which is unrelated to this setting.

### Migrations

This project uses **Alembic**, not just `create_all()` — a deliberate
deviation from the "auto-create via models, never standalone migrations"
convention used elsewhere, because this is financial data that will
accumulate real rows fast; `create_all()` can't alter an existing table
(add a column, tighten a constraint) once there's live data, and the
statutory tables (Phase 2+) need auditable *schema* history alongside
their already-versioned *data* history. Flagging this explicitly per the
plan — confirm/override if you'd rather stick with the create_all-only
convention for this project too.

Apply migrations:

```bash
alembic upgrade head
```

Generate a new migration after changing models:

```bash
alembic revision --autogenerate -m "describe the change"
```

`db/init_db.py` is kept as a fast dev-only alternative (`create_all()` +
seed) for quick iteration, but Alembic is the real path once anything is
deployed with live data.

### Seed data

```bash
python -m app.db.seed.seed_all
```

This seeds (idempotently — safe to re-run):
- An admin user (`username: admin`). **The password is randomly generated
  and printed once to the console on first run** — copy it immediately,
  it is never stored in plaintext anywhere. If you lose it, delete the
  `admin_users` row and re-run the seed, or reset it directly in the DB.
- 5 departments (Engineering, Sales, Marketing, Human Resources, Operations)
  and a few designations.
- 4 work locations with their state codes (Chennai/TN, Mumbai HQ/MH,
  Delhi/DL, Bengaluru/KA) — the state code matters for Phase 2's
  Professional Tax slab lookup.
- The 6 salary components ported verbatim from the frontend mock (BASIC,
  HRA, PF_EE, PT, CANTEEN, TRAVEL_REIM).

### Run the API

```bash
uvicorn app.main:app --reload --port 8000
```

- Health check: `GET http://localhost:8000/health`
- API base: `http://localhost:8000/api/v1`
- Interactive docs: `http://localhost:8000/docs`

CORS is open to `http://localhost:3000` by default (the CRA dev server) —
change `CORS_ORIGINS` in `.env` for other environments.

### Tests

```bash
pytest
```

Tests run against an in-memory SQLite database (see `tests/conftest.py`) —
sufficient for Phase 1 since there's no JSONB-heavy logic yet. Later
phases with heavier Postgres-specific behavior (JSONB queries, etc.) may
need a real Postgres test schema instead.

## Encryption at rest

Aadhaar, PAN and bank account numbers (employee bank accounts, bank file
items and the company debit account) are Fernet-encrypted with
`FIELD_ENCRYPTION_KEY` (`app/core/crypto.py`), and generated bank files are
encrypted on disk. API responses mask them; HR can reveal them per employee.
IFSC code and account number format are still validated in the Pydantic
schema (`app/schemas/employee.py`).

## Auth note

JWT auth (`POST /auth/login`, `GET /auth/me`) protects every endpoint. Users
have a role: `HR` users reach the HR API, `EMPLOYEE` users (logins created
by HR, username = employee code) reach only the `/me/...` self-service API.

## Historical pay profiles

HR can add a closed past interval with
`POST /api/v1/employees/{employee_id}/pay-profiles/historical`. Provide the
usual pay-profile fields, `effective_from`, `effective_to`, and optionally a
`note`. Both dates are inclusive; the end must be before today, and the interval
must not overlap another profile. The operation validates the group and profile,
records an audit entry, and leaves existing profiles and payroll runs unchanged.

## Resignation and exit management

Employees raise a resignation in the Employee Portal (`/me/resignations`). It
is strictly sequential: the **reporting manager** (`Employee.reporting_manager_id`,
must be active with a login; otherwise that step is skipped) approves first
(`/me/team/resignations`), then **HR** gives the final approval
(`/resignations`). HR approval confirms the last working day and notice period,
sets `Employee.notice_start_date` and opens the exit checklist (handover,
pending work, assets, access). The employee's login is not touched by the
resignation; the existing Final Settlement still deactivates it when approved,
so the settlement cannot be approved until the relieving and experience letters
are published (they are downloaded through the portal).

Letters (`app/services/resignation/documents.py`): HR generates -> manager
approves -> HR approves and publishes -> the employee downloads. PDFs are stored
on the `resignation_documents` row and served only to the employee (published
only), the reporting manager (letters sent to them) and HR. Notifications reuse
`app/services/notifications.py` (in-app) and the email outbox, with the existing
"request submitted / decided" email toggles; the progress tracker shown to the
employee is computed from the stored records (`services/resignation/stages.py`).
Migration `d7a1c3e5f902` adds the `resignation_*` tables only.

## Bank account change requests

Employees ask to replace their salary bank account in the Employee Portal
(`POST /me/bank-change-requests`, multipart with the proof document; `GET
/me/bank-change-requests`, `GET /me/bank-details`). The request goes **directly
to HR** (no manager step): `/hr/bank-change-requests` (list, `/counts`, detail,
`/document`, `/approve`, `/reject`). One request per employee can be
`PENDING_HR` at a time (partial unique index); an HR login cannot decide its own
request.

Approving (`app/services/bank_change/workflow.py`) copies the requested details
into the employee's existing active `employee_bank_accounts` row (created only
when the employee has none), stores the previous details in
`old_bank_details_snapshot`, marks the request `APPROVED` and writes the audit
entry, all in the endpoint's single transaction. Rejecting only records the
decision. The requested account number, the snapshot's account number and the
proof document (PDF/JPG/PNG, max 5 MB, content checked) are encrypted at rest;
APIs, audit entries, logs and emails show the account number masked (`XXXX1234`).

Notifications reuse `app/services/notifications.py` (in-app) and the email
outbox. The email goes to the employee's `personal_email` (the work email only
when there is no personal one), honours Settings > Email ("decisions" toggle)
and is delivered by the email job after the transaction commits, with the
outbox's retries; a failed email never undoes the approval, and HR sees its
status (and can retry it) on the request. Migration `b8c4d2e6f1a3` adds the
`bank_change_requests` table only.

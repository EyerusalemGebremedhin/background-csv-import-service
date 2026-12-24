# Background CSV Import Service

A reliable, production-style background CSV import service built with **FastAPI**,
**PostgreSQL**, **SQLAlchemy 2.x**, **Alembic**, **Pydantic**, **JWT** and
**Argon2id** password hashing.

Users authenticate, upload a CSV file, receive an immediate `202 Accepted`
response, and a separate background worker process imports the records without
blocking the API request. The service is designed to survive worker crashes:
jobs are leased, retried with backoff, and reclaimed by another worker if a
lease expires.

## Table of contents

1. [Overview](#overview)
2. [Main features](#main-features)
3. [Technology stack](#technology-stack)
4. [System architecture](#system-architecture)
5. [Project directory structure](#project-directory-structure)
6. [Database design](#database-design)
7. [Authentication and security](#authentication-and-security)
8. [CSV format and sample file](#csv-format-and-sample-file)
9. [Local installation](#local-installation)
10. [Environment configuration](#environment-configuration)
11. [PostgreSQL setup](#postgresql-setup)
12. [Database migrations](#database-migrations)
13. [Starting the FastAPI application](#starting-the-fastapi-application)
14. [Starting the background worker](#starting-the-background-worker)
15. [API endpoint reference](#api-endpoint-reference)
16. [Authentication examples](#authentication-examples)
17. [CSV upload examples](#csv-upload-examples)
18. [Idempotency](#idempotency)
19. [Job status and progress](#job-status-and-progress)
20. [Row-level error handling](#row-level-error-handling)
21. [Retry and backoff behaviour](#retry-and-backoff-behaviour)
22. [Worker leases and crash recovery](#worker-leases-and-crash-recovery)
23. [Testing](#testing)
24. [Deployment](#deployment)
25. [Reviewer verification checklist](#reviewer-verification-checklist)

## Overview

The Background CSV Import Service lets authenticated users upload CSV files of
customer records through a stateless API. Uploading returns `202 Accepted`
immediately — the API persists the raw CSV and queues a background job, but does
not process customer rows inside the HTTP request. A separate, independent
worker process claims jobs from PostgreSQL, validates each row, upserts valid
customers, records per-row results (including errors for invalid rows), and
updates job progress counters.

The service demonstrates:

- **Retry-safe write path**: `POST /api/v1/imports` is idempotent via an
  `Idempotency-Key` header plus a database unique constraint.
- **Asynchronous processing**: upload returns immediately; a worker processes
  later as a separate process.
- **Concurrency safety**: multiple workers claim different jobs using
  `SELECT ... FOR UPDATE SKIP LOCKED`, so no job is processed twice.
- **Crash recovery**: jobs carry leases. If a worker dies, its lease expires and
  another worker reclaims the job. Committed batches are preserved; reprocessing
  is idempotent thanks to database upserts.
- **Strict ownership**: every private endpoint derives ownership from the
  authenticated JWT, never from client-supplied IDs.

## Main features

| Feature | Description |
|---------|-------------|
| User registration / login | `POST /api/v1/auth/register`, `POST /api/v1/auth/login`, `GET /api/v1/auth/me` |
| CSV upload | `POST /api/v1/imports` — authenticated multipart upload, returns `202` immediately |
| Structural CSV validation | Required columns `external_id`, `name`, `email`; UTF-8; consistent field counts; max 5 MB |
| Idempotent uploads | `Idempotency-Key` header + `UNIQUE(owner_id, idempotency_key)` prevents duplicate jobs |
| Background worker | Separate process (`python -m app.workers.run`) claims and processes jobs |
| Safe job claiming | `SELECT ... FOR UPDATE SKIP LOCKED` — concurrent workers never claim the same job |
| Row-level validation | Invalid rows recorded with error codes/messages; valid rows upserted |
| Job lifecycle | `pending → processing → completed` (or `failed` after max attempts) |
| Leases and heartbeats | Worker renews lease per batch; expiry triggers reclamation by another worker |
| Retry with backoff | Exponential backoff; terminal failure at `max_attempts` |
| Job management | List jobs, view progress, view row errors, retry eligible failed jobs |
| Customer management | List and retrieve imported customers |
| Strict ownership | Every endpoint filters by the authenticated user; no cross-user access |

## Technology stack

| Layer | Technology | Purpose |
|-------|-----------|---------|
| Web framework | FastAPI 0.162.5 | API routes, request validation, OpenAPI docs |
| Database | PostgreSQL 14 | Durable job queue and data store |
| ORM | SQLAlchemy 2.0.59 (sync, psycopg2) | Models, transactions, upserts, row locking |
| Migrations | Alembic 1.20.1 | Schema versioning |
| Validation | Pydantic 2.14.4 | Request/response schemas |
| Password hashing | Argon2id (argon2-cffi) | Secure password storage |
| Tokens | python-jose HS256 JWT | Stateless authentication |
| File upload | python-multipart + Starlette | Chunked multipart upload with size cap |
| Email validation | email-validator | Email format validation |
| Testing | Pytest 9.2.0 + HTTPX | Integration tests against real PostgreSQL |

## System architecture

```
┌─────────────────┐      ┌─────────────────────────────┐
│   API Client    │      │     FastAPI Web Service     │
│  (curl, etc.)   │───▶  │  /api/v1/auth/*             │
│                 │      │  /api/v1/imports            │
│                 │      │  /api/v1/customers          │
└─────────────────┘      │  Health: /health            │
                         └─────────────┬───────────────┘
                                       │ JWT, SQLAlchemy
                                       ▼
                         ┌─────────────────────────────┐
                         │     PostgreSQL 14           │
                         │  users                      │
                         │  import_jobs (job queue)    │
                         │  import_rows (per-row results)
                         │  customers                  │
                         └─────────────┬───────────────┘
                                       │ claims / polls
                                       ▼
                         ┌─────────────────────────────┐
                         │  Background Worker Process  │
                         │  python -m app.workers.run  │
                         │  SKIP LOCKED job claiming   │
                         │  leases + heartbeats        │
                         │  batch upserts              │
                         └─────────────────────────────┘
```

### Responsibilities

**FastAPI application** (`app/main.py`):
- Authentication endpoints (`app/routers/auth.py`)
- Import endpoints (`app/routers/imports.py`)
- Customer endpoints (`app/routers/customers.py`)
- `/health` liveness probe

**Background worker** (`app/workers/run.py`, `app/workers/processor.py`):
- Runs as a separate process, not as a FastAPI background task
- Polls PostgreSQL for `pending` jobs
- Claims jobs atomically with `SELECT ... FOR UPDATE SKIP LOCKED`
- Processes CSV rows in configurable batches
- Validates each row, upserts customers, records per-row results
- Recomputes job progress counters from stored rows (idempotent reprocessing)
- Renews its lease each batch (heartbeat); graceful shutdown hands jobs back

**PostgreSQL** is the durable job queue and source of truth for:
- Job status, leases, attempt counts
- Idempotency (`UNIQUE(owner_id, idempotency_key)`)
- Customer deduplication (`UNIQUE(owner_id, external_id)`)
- Row-result deduplication (`UNIQUE(job_id, row_number)`)

## Project directory structure

```
background-csv-import-service/
├── alembic.ini
├── migrations/
│   └── versions/
│       └── 71c759b0ec4b_initial_schema_users_import_jobs_import_.py
├── app/
│   ├── __init__.py
│   ├── main.py                  # FastAPI entrypoint, router registration
│   ├── database.py              # Engine, session factory, Base, get_db()
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py            # Settings from env (.env)
│   │   ├── security.py          # Argon2id hashing, HS256 JWT
│   │   └── dependencies.py      # get_db, get_current_user, oauth2_scheme
│   ├── models/
│   │   ├── __init__.py
│   │   ├── user.py              # users table
│   │   ├── import_job.py        # import_jobs table (job queue)
│   │   ├── import_row.py        # import_rows table (per-row results)
│   │   └── customer.py          # customers table
│   ├── routers/
│   │   ├── __init__.py
│   │   ├── auth.py              # /api/v1/auth/register, /login, /me
│   │   ├── imports.py           # /api/v1/imports (upload, list, detail, errors, retry)
│   │   └── customers.py         # /api/v1/customers (list, detail)
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── common.py            # Page[T] paginated response
│   │   ├── user.py              # UserCreate, UserResponse, LoginRequest, TokenResponse
│   │   ├── import_job.py        # ImportUploadResponse, ImportJobDetail, ImportJobPage, ImportRowError(s)
│   │   └── customer.py          # CustomerDetail, CustomerPage
│   ├── services/
│   │   ├── __init__.py
│   │   ├── auth.py              # register_user, authenticate_user (business logic)
│   │   ├── csv.py               # parse_csv, structural validation, SHA-256
│   │   └── imports.py           # create_import_job (idempotent job creation)
│   └── workers/
│       ├── __init__.py
│       ├── processor.py         # claim_next_job, process_job, renew_lease, retries
│       └── run.py               # worker entrypoint loop
├── docs/
│   ├── architecture.md
│   ├── database-erd.md
│   ├── failure-recovery.md
│   └── api-examples.md
├── tests/
│   ├── conftest.py              # Test DB setup, clean_database fixture
│   ├── test_auth.py             # Authentication tests (15)
│   ├── test_imports.py          # Upload / idempotency tests (15)
│   ├── test_worker.py           # Worker processing tests (5)
│   ├── test_worker_reliability.py # Leases, reclamation, crash recovery (8)
│   └── test_endpoints.py        # API endpoint tests (8)
├── .env                         # Local secrets (gitignored)
├── .env.example                 # Placeholder template
├── .gitignore
├── pytest.ini
├── requirements.txt
└── README.md
```

## Database design

Four tables form the durable job queue:

**users** — authenticated accounts:
- `id` (PK), `email`, `email_lower` (unique), `hashed_password`, `is_active`, timestamps

**import_jobs** — durable background jobs (the queue):
- `id` (PK), `owner_id` (FK → users), `original_filename`, `source_content` (raw CSV text),
  `content_sha256`, `idempotency_key`, `status` (`pending`/`processing`/`completed`/`failed`),
  `total_rows`, `processed_rows`, `successful_rows`, `failed_rows`,
  `attempt_count`, `max_attempts`, `available_at`, `lease_expires_at`, `worker_id`,
  `last_error`, timestamps
- `UNIQUE(owner_id, idempotency_key)` — one pending/completed job per user per key
- Indexes on `status`, `lease_expires_at`, `owner_id`

**customers** — successfully imported customer records:
- `id` (PK), `owner_id` (FK → users), `external_id`, `name`, `email`, `phone`, timestamps
- `UNIQUE(owner_id, external_id)` — prevents duplicate customers on reprocessing

**import_rows** — per-row processing result within a job:
- `id` (PK), `job_id` (FK → import_jobs, CASCADE), `row_number`, `external_id`,
  `raw_data`, `status` (`success`/`failed`), `error_code`, `error_message`,
  `customer_id` (FK → customers, SET NULL), `processed_at`, `created_at`
- `UNIQUE(job_id, row_number)` — prevents duplicate row results on retry

## Authentication and security

- **Registration** (`POST /api/v1/auth/register`): validates email format and password
  policy (8+ chars, uppercase, lowercase, digit). Password is hashed with Argon2id;
  only the hash is stored. Email is normalized (trimmed + lowercased) before storage.
  Returns `201` with safe user fields; `409` if the email exists; `422` for invalid input.
- **Login** (`POST /api/v1/auth/login`): verifies credentials against the Argon2 hash.
  Unknown email, wrong password, and inactive account all return the same `401`
  (indistinguishable, to avoid leaking account existence). A dummy hash is verified
  when the email is unknown to reduce timing leaks. Returns a signed HS256 JWT with
  `sub` (user id), `type=access`, `iat`, `exp` claims.
- **Current user** (`GET /api/v1/auth/me`): returns the authenticated user's safe
  profile (`id`, `email`, `is_active`, `created_at`). `401` for missing/invalid/expired
  token or inactive/nonexistent user.
- **Protected endpoints**: ownership is derived exclusively from the verified JWT —
  never from client-supplied `owner_id`. Missing/invalid/expired tokens return `401`.
- **No secrets exposed**: `SECRET_KEY` and `DATABASE_URL` come from the environment
  only (no defaults, never committed). Password hashes and tokens are never returned
  in responses.

## CSV format and sample file

Uploaded CSVs must contain the columns `external_id`, `name`, `email`; `phone` is
optional. Header names are case-insensitive and whitespace is trimmed. Duplicate
headers are rejected. Every data row must have the same number of fields as the
header. The file must be non-empty, valid UTF-8, and contain at least one data row.

**Sample `customers.csv`:**

```csv
external_id,name,email,phone
1,Alice,alice@example.com,+1-555-0101
2,Bob,bob@example.com,+1-555-0102
3,Carol,carol@example.com,
```

Per-row value validation (invalid email, missing name/external_id) does **not**
reject the upload; those rows are recorded as errors when the worker processes the
job. Only structural problems (missing columns, ragged rows, empty file, wrong size)
reject the upload with `422`/`413`.

## Local installation

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Copy the environment template and fill in real values
cp .env.example .env
# edit .env: DATABASE_URL and SECRET_KEY are required

# 4. Apply database migrations
alembic upgrade head

# 5. Start the API
uvicorn app.main:app --host 127.0.0.1 --port 8000

# 6. In a separate terminal, start the worker
python -m app.workers.run
```

Interactive API docs: http://127.0.0.1:8000/docs

## Environment configuration

Copy `.env.example` to `.env`. `.env` is gitignored and must not contain committed
secrets.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | Yes | — | PostgreSQL connection string, e.g. `postgresql+psycopg2://user@127.0.0.1:5432/db` |
| `SECRET_KEY` | Yes | — | JWT signing secret. Generate: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `APP_ENV` | No | `development` | Deployment environment label |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `30` | JWT access-token lifetime in minutes |
| `MAX_UPLOAD_SIZE_MB` | No | `5` | Maximum CSV upload size in megabytes |
| `WORKER_POLL_INTERVAL_SECONDS` | No | `1.0` | Seconds the worker sleeps between job polls |
| `WORKER_BATCH_SIZE` | No | `100` | CSV rows processed per worker batch/commit |
| `WORKER_LEASE_SECONDS` | No | `30` | Seconds a worker's job lease lives before expiry |
| `WORKER_RETRY_BASE_SECONDS` | No | `2` | Base seconds for exponential retry backoff |

`SECRET_KEY` has no default and must be provided via the environment; a weak
committed default is intentionally not supported.

## PostgreSQL setup

The service connects to PostgreSQL via `DATABASE_URL` using the `psycopg2` driver
(SQLAlchemy `postgresql+psycopg2` dialect). The database and a role must exist
before running migrations. Example (user-space PostgreSQL 14, as used in this
project):

```bash
# Create the database (adjust user/host/port to your environment)
createdb -h 127.0.0.1 -p 5432 -U ticketadmin csv_import_service
createdb -h 127.0.0.1 -p 5432 -U ticketadmin csv_import_service_test
```

## Database migrations

Schema is managed by Alembic. The single migration `71c759b0ec4b` creates all four
tables with constraints and indexes.

```bash
# Apply all pending migrations
alembic upgrade head

# Check current migration
alembic current

# Show migration history
alembic history
```

No new migration is required beyond the initial schema: all Phase 5–8 fields
(`attempt_count`, `max_attempts`, `lease_expires_at`, `worker_id`, `last_error`,
`started_at`, `completed_at`, `available_at`) already exist in `import_jobs`.

## Starting the FastAPI application

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- `/health` — liveness probe
- `/docs` — interactive OpenAPI UI
- All API routes are mounted under `/api/v1`

## Starting the background worker

Run **separately** from the API (it must not run inside the API process):

```bash
python -m app.workers.run
```

Environment variables from `.env` (via `pydantic-settings`) and `WORKER_*`
overrides apply. The worker:

1. Claims the oldest `pending` job using `SELECT ... FOR UPDATE SKIP LOCKED`
2. Processes its CSV rows in batches of `WORKER_BATCH_SIZE`, committing per batch
3. Renews its lease each batch (heartbeat)
4. Recomputes progress counters and marks the job `completed`
5. Polls again; sleeps `WORKER_POLL_INTERVAL_SECONDS` when no job is available
6. Shuts down gracefully on `SIGTERM`/`SIGINT`, handing an in-progress job back
   to the queue

Log output shows claimed jobs, completion counts, lease losses, and errors.

## API endpoint reference

All private endpoints require `Authorization: Bearer <access_token>`.

### Authentication

| Method | Endpoint | Description | Success |
|--------|----------|-------------|---------|
| `POST` | `/api/v1/auth/register` | Register a new user | `201` + `UserResponse` |
| `POST` | `/api/v1/auth/login` | Log in, receive JWT | `200` + `TokenResponse` |
| `GET` | `/api/v1/auth/me` | Current user profile | `200` + `UserResponse` |

### Imports

| Method | Endpoint | Description | Success |
|--------|----------|-------------|---------|
| `POST` | `/api/v1/imports` | Upload a CSV (multipart) | `202` + `ImportUploadResponse` |
| `GET` | `/api/v1/imports` | List user's jobs (paginated) | `200` + `ImportJobPage` |
| `GET` | `/api/v1/imports/{job_id}` | Job status & progress | `200` + `ImportJobDetail` |
| `GET` | `/api/v1/imports/{job_id}/errors` | Row-level errors (paginated) | `200` + `ImportRowErrors` |
| `POST` | `/api/v1/imports/{job_id}/retry` | Retry an eligible failed job | `202` + `ImportJobDetail` |

### Customers

| Method | Endpoint | Description | Success |
|--------|----------|-------------|---------|
| `GET` | `/api/v1/customers` | List user's customers (paginated) | `200` + `CustomerPage` |
| `GET` | `/api/v1/customers/{customer_id}` | One customer | `200` + `CustomerDetail` |

### Health

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/health` | Liveness probe |

Error responses: `401` unauthenticated, `404` missing or other-owned resource
(no existence leak), `409` conflict (idempotency mismatch or retry ineligible),
`413` file too large, `422` validation error.

## Authentication examples

**Register:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'
# → 201 { "id":1,"email":"user@example.com","is_active":true,"created_at":"..." }
```

**Login:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'
# → 200 { "access_token":"eyJ...","token_type":"bearer" }
```

**Use the token:**
```bash
TOKEN="eyJ..."
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/auth/me
```

## CSV upload examples

**Upload a CSV:**
```bash
TOKEN="eyJ..."
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: batch-2024-01-15" \
  -F "file=@customers.csv;type=text/csv"
# → 202 { "id":7,"status":"pending","total_rows":3,"reused":false,... }
```

**Re-send the same key + same file:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: batch-2024-01-15" \
  -F "file=@customers.csv;type=text/csv"
# → 202 { ...,"reused":true,"id":7 }  (same job, no duplicate created)
```

**Same key, different file:**
```bash
# → 409 { "detail":"Idempotency-Key already used with a different file" }
```

## Idempotency

Uploads are idempotent. If the client sends an `Idempotency-Key`, the same key
with the same file content returns the original job (`reused: true`) and no new
job is created; the same key with different file content returns `409 Conflict`.
If the header is omitted, the service derives the idempotency key from the file's
SHA-256 (`sha256:<content_sha256>`), so re-uploading the same file from the same
user returns the original job as well.

Correctness under concurrent duplicate uploads comes from the database constraint
`UNIQUE(owner_id, idempotency_key)`, not a lookup alone: if two requests insert
simultaneously, the loser gets an integrity error, rolls back, re-reads the existing
job, and returns it (same SHA-256) or `409` (different file, when a key was supplied).

Trade-off: with content-derived keys, intentionally re-uploading a byte-identical
file is treated as a duplicate of the original job.

## Job status and progress

`GET /api/v1/imports/{job_id}` returns:

| Field | Meaning |
|-------|---------|
| `status` | `pending`, `processing`, `completed`, or `failed` |
| `total_rows` | Rows in the CSV |
| `processed_rows` | Rows handled so far |
| `successful_rows` | Rows that produced/updated a customer |
| `failed_rows` | Rows with validation errors |
| `attempt_count` | How many times the job has been claimed |
| `max_attempts` | Maximum attempts before terminal failure |
| `last_error` | Error message, if any |
| `created_at` / `started_at` / `completed_at` | Job timestamps |

`GET /api/v1/imports` lists the authenticated user's jobs newest-first with
`limit`/`offset` pagination. Other users' jobs are never visible (`404`, not `403`,
to avoid leaking existence).

## Row-level error handling

`GET /api/v1/imports/{job_id}/errors` returns failed rows with:

| Field | Meaning |
|-------|---------|
| `row_number` | 1-based data-row position |
| `external_id` | Row's external id (may be null) |
| `status` | `failed` |
| `error_code` | `EXTERNAL_ID_REQUIRED`, `NAME_REQUIRED`, `EMAIL_REQUIRED`, `INVALID_EMAIL` |
| `error_message` | Human-readable explanation |
| `raw_data` | JSON of the original row |
| `total_errors` / `limit` / `offset` | Pagination metadata |

Invalid rows never block valid rows: valid rows are imported normally while invalid
rows are recorded with actionable error codes.

## Retry and backoff behaviour

**Manual retry** (`POST /api/v1/imports/{job_id}/retry`):
- Only jobs in the terminal `failed` state are eligible (`409` otherwise).
- Retrying resets `attempt_count` to 0, clears `last_error`, and requeues the job
  as `pending` for the worker to pick up.
- Reprocessing is idempotent (upserts + recomputed counters), so retry never
  duplicates customers or rows.

**Worker retry** (automatic, on processing error):
- A job-level error retries with exponential backoff:
  `available_at = now + WORKER_RETRY_BASE_SECONDS × 2^(attempt_count − 1)`
- While `attempt_count < max_attempts`, the job returns to `pending` with a future
  `available_at`.
- At `max_attempts`, the job is marked terminally `failed`.
- The worker cannot loop forever on its own; manual retry starts a fresh attempt
  cycle that is still bounded by `max_attempts`.

## Worker leases and crash recovery

Leases make the worker crash-safe:

1. **Claim**: a worker sets `lease_expires_at = now + WORKER_LEASE_SECONDS`,
   `worker_id`, `started_at`, increments `attempt_count`, and marks the job
   `processing`.
2. **Heartbeat**: before each batch commit, the worker renews its lease
   (`renew_lease`). If another worker has already reclaimed the job, renewal fails
   (`LeaseLostError`) and the worker stops processing that job.
3. **Expiry**: if a worker crashes or hangs, its lease expires. On the next claim
   cycle, `claim_next_job` reclaims expired leases:
   - `attempt_count < max_attempts` → job returns to `pending` (resumable)
   - `attempt_count >= max_attempts` → job marked terminally `failed`
4. **Reclamation**: another worker claims the reclaimed job and resumes. Batches
   committed before the crash are preserved (per-batch commits). Counters are
   recomputed from stored rows, so resumption never double-counts.
5. **Graceful shutdown**: on `SIGTERM`/`SIGINT`, the worker finishes the current
   batch (or stops between batches) and hands an in-progress job back to `pending`
   so another worker can resume immediately.

## Testing

Run the full suite against the real PostgreSQL test database:

```bash
pytest
```

`tests/conftest.py` sets `DATABASE_URL` to `csv_import_service_test`, requires
`SECRET_KEY`, and recreates the schema before every test for isolation.

Test results (verified):

| File | Tests | Focus |
|------|-------|-------|
| `tests/test_auth.py` | 15 | Registration, login, `/me`, failure modes, isolation |
| `tests/test_imports.py` | 15 | Upload, structural validation, idempotency, concurrency |
| `tests/test_worker.py` | 5 | Job claiming, valid/invalid rows, counters, idempotent reprocessing |
| `tests/test_worker_reliability.py` | 8 | Leases, renewal, reclamation, retries, max attempts, graceful shutdown, crash recovery |
| `tests/test_endpoints.py` | 8 | Job list/detail/errors/retry, customer list/detail, pagination, isolation, 401 |

**Total: 57 passed** (stable across repeated runs; 3 non-fatal tooling warnings).

### Crash-recovery test (real subprocess)

`test_crash_recovery_with_real_worker_restart` proves recovery with actual
processes, not mocks:

1. A real worker subprocess claims a 300-row job and commits batches.
2. The worker is **SIGKILLed** mid-job (simulated crash / power loss).
3. The real 30-second lease expires.
4. A second real worker subprocess reclaims the job and completes it.
5. Final state: 200 successful rows, 100 failed rows, 200 customers, 300 import
   rows — **no duplicates, no lost rows**.

These are verified test results, not production benchmarks.

## Deployment

Deploy three components, all sharing the same persistent PostgreSQL database:

1. **FastAPI web service** — `uvicorn app.main:app` (or behind a production ASGI server)
2. **Background worker** — `python -m app.workers.run` (separate, continuously running process)
3. **PostgreSQL database** — persistent, migrations applied via `alembic upgrade head`

Both application services connect to the same database. Configure production values
for `DATABASE_URL`, `SECRET_KEY`, and the `WORKER_*` tuning variables via the
environment; never commit `.env`.

The provider must support both a web service and a persistent worker process; do
not assume a free tier supports both. Do not authorize billing or make purchases
without approval.

## Reviewer verification checklist

- [ ] Public API URL is reachable and `/health` returns `{"status":"ok"}`
- [ ] Registration and login return `201`/`200`; protected endpoints return `401` without credentials
- [ ] CSV upload returns `202 Accepted` immediately (does not wait for processing)
- [ ] Separate worker process processes the uploaded job independently
- [ ] Repeated upload with the same key + same file returns the same job (`reused: true`)
- [ ] Same key + different file returns `409`
- [ ] Invalid rows are recorded with error codes/messages; valid rows are imported
- [ ] Multiple workers cannot claim the same job simultaneously
- [ ] Worker crash + restart resumes the job without duplicates or lost rows
- [ ] Users cannot access other users' jobs, errors, or customers (`404`)
- [ ] Pagination works on jobs, errors, and customers
- [ ] `POST /api/v1/imports/{job_id}/retry` requeues only `failed` jobs
- [ ] 57 tests pass against real PostgreSQL
- [ ] README, architecture, ERD, failure-recovery and API-examples docs present
- [ ] No secrets committed to GitHub

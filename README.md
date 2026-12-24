# Background CSV Import Service

A FastAPI backend that lets authenticated users upload CSV files of customer records. Uploads return `202 Accepted` immediately; a separate background worker process imports the rows asynchronously, with crash recovery, retries, and idempotent job creation.

Live API: https://csv-import-api-hur3.onrender.com
Swagger docs: https://csv-import-api-hur3.onrender.com/docs
Health check: https://csv-import-api-hur3.onrender.com/health

## What it does

Users register with email and password, log in to receive a JWT, then upload a CSV file. The API persists the raw CSV, creates a background import job, and responds immediately. A separate worker process claims the job from PostgreSQL, validates each row, upserts valid customers, records per-row errors for invalid rows, and updates progress counters. Jobs are leased so that if a worker crashes, another worker can reclaim and resume the job without duplicating data.

## Features

- User registration and login with Argon2id password hashing and HS256 JWT tokens
- CSV upload returns `202 Accepted` immediately; processing happens in a separate worker process
- Structural CSV validation on upload (required columns, consistent field counts, max 5 MB, valid UTF-8)
- Row-level validation deferred to the worker (invalid rows recorded with error codes; valid rows still imported)
- Idempotent uploads via `Idempotency-Key` header (optional — when omitted, the key is derived from the file's SHA-256)
- Safe job claiming with `SELECT ... FOR UPDATE SKIP LOCKED` so concurrent workers never claim the same job
- Worker leases and heartbeats; expired leases are reclaimed by another worker
- Exponential backoff retries with a configurable max attempts before terminal failure
- Strict ownership: every private endpoint derives ownership from the verified JWT
- Paginated job, error, and customer listings with no cross-user access
- Manual retry endpoint for terminally failed jobs

## Technology stack

| Layer | Technology | Version |
|-------|-----------|---------|
| Language | Python | 3.10.12 (tested; other versions may work but have not been verified) |
| Web framework | FastAPI | 0.162.5 |
| Database | PostgreSQL | 14 |
| ORM | SQLAlchemy | 2.0.59 (sync, psycopg2) |
| Migrations | Alembic | 1.20.1 |
| Validation | Pydantic | 2.14.4 |
| Password hashing | Argon2id (argon2-cffi) | 23.1.0 |
| Tokens | python-jose HS256 JWT | 3.3.0 |
| File upload | python-multipart | 0.0.32 |
| Email validation | email-validator | 2.4.0 |
| Testing | Pytest + HTTPX | 9.2.0 / 0.29.0 |
| Server | Uvicorn | 0.54.0 |

No `pyproject.toml` or `setup.py` is present; the Python version is based on the environment used for development and testing.

## Prerequisites

- Python 3.10.12 (tested; other versions may work but have not been verified)
- PostgreSQL 14 (tested with user-space installation on 127.0.0.1)
- pip (comes with Python)
- Git
- A virtual environment tool (`python -m venv`, included with Python)

## Project structure

```
background-csv-import-service/
├── app/
│   ├── main.py              # FastAPI entrypoint, router registration, /health
│   ├── database.py          # SQLAlchemy engine, session factory, Base, get_db()
│   ├── core/
│   │   ├── config.py        # Settings from environment / .env
│   │   ├── security.py      # Argon2id hashing, HS256 JWT create/decode
│   │   └── dependencies.py  # get_db, get_current_user (HTTPBearer)
│   ├── models/              # SQLAlchemy models: user, import_job, import_row, customer
│   ├── routers/             # auth, imports, customers
│   ├── schemas/             # Pydantic request/response models
│   ├── services/            # auth logic, CSV parsing, idempotent job creation
│   └── workers/             # processor (claim, process, lease, retry), run (entrypoint)
├── migrations/
│   └── versions/
│       └── 71c759b0ec4b_initial_schema_users_import_jobs_import_.py
├── docs/
│   ├── architecture.md
│   ├── database-erd.md
│   ├── failure-recovery.md
│   └── api-examples.md
├── tests/
│   ├── conftest.py          # Test DB setup, clean_database fixture
│   ├── test_auth.py         # 15 tests
│   ├── test_imports.py      # 20 tests
│   ├── test_worker.py       # 5 tests
│   ├── test_worker_reliability.py  # 9 tests
│   └── test_endpoints.py    # 11 tests
├── .env.example             # Environment template
├── .gitignore
├── alembic.ini
├── pytest.ini
├── requirements.txt
└── README.md
```

## Environment variables

Copy `.env.example` to `.env`. `.env` is gitignored and must not contain committed secrets.

| Variable | Required | Default | Source | Description |
|----------|----------|---------|--------|-------------|
| `DATABASE_URL` | Yes | — | Environment / `.env` | PostgreSQL connection string, e.g. `postgresql+psycopg2://user@127.0.0.1:5432/db` |
| `SECRET_KEY` | Yes | — | Environment / `.env` | JWT signing secret. Generate: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `APP_ENV` | No | `development` | Environment / `.env` | Deployment environment label |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `30` | Environment / `.env` | JWT access-token lifetime in minutes |
| `MAX_UPLOAD_SIZE_MB` | No | `5` | Environment / `.env` | Maximum CSV upload size in megabytes |
| `WORKER_POLL_INTERVAL_SECONDS` | No | `1.0` | Environment / `.env` | Seconds the worker sleeps between job polls |
| `WORKER_BATCH_SIZE` | No | `100` | Environment / `.env` | CSV rows processed per worker batch/commit |
| `WORKER_LEASE_SECONDS` | No | `30` | Environment / `.env` | Seconds a worker's job lease lives before expiry |
| `WORKER_RETRY_BASE_SECONDS` | No | `2` | Environment / `.env` | Base seconds for exponential retry backoff |
| `AUTH_RATE_LIMIT_MAX_REQUESTS` | No | `5` | Environment / `.env` | Max auth requests (register/login) per IP per window |
| `AUTH_RATE_LIMIT_WINDOW_SECONDS` | No | `60` | Environment / `.env` | Sliding-window length in seconds for auth rate limiting |
| `RATE_LIMIT_TRUSTED_PROXIES` | No | `""` | Environment / `.env` | Comma-separated trusted proxy IPs; only then is X-Forwarded-For used |
| `RATE_LIMIT_MAX_KEYS` | No | `10000` | Environment / `.env` | Cap on distinct rate-limit keys kept in memory |

`SECRET_KEY` has no default and must be provided via the environment. The service will not start without `DATABASE_URL` and `SECRET_KEY`.

## Installation and local setup

```bash
# 1. Clone the repository
git clone https://github.com/EyerusalemGebremedhin/background-csv-import-service.git
cd background-csv-import-service

# 2. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Copy the environment template and fill in real values
cp .env.example .env
# Edit .env: set DATABASE_URL and SECRET_KEY

# 5. Create the application database (adjust user/host/port to your environment)
createdb -h 127.0.0.1 -p 5432 -U ticketadmin csv_import_service

# Note: tests use a separate PostgreSQL instance on port 5433.
# Set up a local PostgreSQL instance on port 5433 and create:
createdb -h 127.0.0.1 -p 5433 -U ticketadmin csv_import_service_test

# 6. Apply database migrations
alembic upgrade head

# 7. Start the API
uvicorn app.main:app --host 127.0.0.1 --port 8000

# 8. In a separate terminal, start the worker
python -m app.workers.run
```

Interactive API docs: http://127.0.0.1:8000/docs

After step 7, `GET /health` should return `{"status":"ok"}`. After step 8, the worker logs "worker started" and begins polling for jobs.

## Database setup and migrations

The service connects to PostgreSQL via `DATABASE_URL` using the `psycopg2` driver (SQLAlchemy `postgresql+psycopg2` dialect). The database and a role must exist before running migrations.

The application uses port **5432** (`csv_import_service` database). The test suite uses a separate PostgreSQL instance on port **5433** (`csv_import_service_test` database). Both must be running for the application and tests to work respectively.

Schema is managed by Alembic. The single migration `71c759b0ec4b` creates all four tables (`users`, `import_jobs`, `import_rows`, `customers`) with constraints and indexes.

```bash
# Apply all pending migrations
alembic upgrade head

# Check current migration
alembic current

# Show migration history
alembic history
```

No new migration is required beyond the initial schema: all reliability fields (`attempt_count`, `max_attempts`, `lease_expires_at`, `worker_id`, `last_error`, `started_at`, `completed_at`, `available_at`) already exist in `import_jobs`.

## Authentication

**Registration** — `POST /api/v1/auth/register`
- Request body: `{"email": "user@example.com", "password": "SecurePass123"}`
- Password policy: 8+ characters, at least one uppercase, one lowercase, one digit
- Email is normalized (trimmed + lowercased) before storage
- Success: `201` with `{"id": 1, "email": "user@example.com", "is_active": true, "created_at": "..."}`
- `409` if the email is already registered
- `422` for invalid input (bad email format, weak password)

**Login** — `POST /api/v1/auth/login`
- Request body: `{"email": "user@example.com", "password": "SecurePass123"}`
- Success: `200` with `{"access_token": "eyJ...", "token_type": "bearer"}`
- `401` for unknown email, wrong password, or inactive account (all indistinguishable)

**Current user** — `GET /api/v1/auth/me`
- Header: `Authorization: Bearer <access_token>`
- Success: `200` with `{"id": 1, "email": "user@example.com", "is_active": true, "created_at": "..."}`
- `401` for missing/invalid/expired token or inactive/nonexistent user

## API documentation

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
| `GET` | `/health` | Liveness probe (no DB check) |
| `GET` | `/health/ready` | Database readiness probe (`SELECT 1`) |

Error responses: `401` unauthenticated, `404` missing or other-owned resource (no existence leak), `409` conflict (idempotency mismatch or retry ineligible), `413` file too large, `422` validation error, `429` too many requests (auth rate limit).

### Detailed endpoint reference

#### POST /api/v1/auth/register

- **Authentication:** None
- **Request body:** `{"email": "user@example.com", "password": "SecurePass123"}`
- **Success:** `201` — `{"id": 1, "email": "user@example.com", "is_active": true, "created_at": "..."}`
- **Errors:** `409` (email already registered), `422` (invalid email or weak password), `429` (rate limited; `Retry-After` header gives seconds)
- **curl:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'
```

#### POST /api/v1/auth/login

- **Authentication:** None
- **Request body:** `{"email": "user@example.com", "password": "SecurePass123"}`
- **Success:** `200` — `{"access_token": "eyJ...", "token_type": "bearer"}`
- **Errors:** `401` (incorrect email or password), `429` (rate limited; `Retry-After` header gives seconds)
- **curl:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'
```

#### GET /api/v1/auth/me

- **Authentication:** Bearer token
- **Success:** `200` — `{"id": 1, "email": "user@example.com", "is_active": true, "created_at": "..."}`
- **Errors:** `401` (missing/invalid/expired token)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/auth/me
```

#### POST /api/v1/imports

- **Authentication:** Bearer token
- **Headers:** `Authorization: Bearer <token>`, optional `Idempotency-Key: <key>`
- **Request body:** multipart form with `file` field (CSV file)
- **Success:** `202` — `{"id": 7, "owner_id": 1, "status": "pending", "original_filename": "customers.csv", "content_sha256": "...", "idempotency_key": "batch-2024-01-15", "total_rows": 3, "created_at": "...", "reused": false}`
- **Errors:** `401` (unauthenticated), `409` (idempotency key reused with different file), `413` (file too large), `422` (structural CSV error or missing filename)
- **curl:**
```bash
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: batch-2024-01-15" \
  -F "file=@customers.csv;type=text/csv"
```

#### GET /api/v1/imports

- **Authentication:** Bearer token
- **Query params:** `limit` (1-100, default 20), `offset` (default 0)
- **Success:** `200` — `{"items": [...], "total": 5, "limit": 20, "offset": 0}`
- **Errors:** `401` (unauthenticated)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/imports?limit=20&offset=0"
```

#### GET /api/v1/imports/{job_id}

- **Authentication:** Bearer token
- **Path param:** `job_id` (integer)
- **Success:** `200` — `{"id": 7, "owner_id": 1, "status": "completed", "original_filename": "customers.csv", "content_sha256": "...", "idempotency_key": "batch-2024-01-15", "total_rows": 3, "processed_rows": 3, "successful_rows": 3, "failed_rows": 0, "attempt_count": 1, "max_attempts": 3, "last_error": null, "created_at": "...", "started_at": "...", "completed_at": "...", "available_at": "...", "lease_expires_at": null}`
- **Errors:** `401` (unauthenticated), `404` (missing or other-owned job)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/imports/7
```

#### GET /api/v1/imports/{job_id}/errors

- **Authentication:** Bearer token
- **Path param:** `job_id` (integer)
- **Query params:** `limit` (1-100, default 20), `offset` (default 0)
- **Success:** `200` — `{"job_id": 7, "total_errors": 1, "limit": 20, "offset": 0, "items": [{"row_number": 2, "external_id": "2", "status": "failed", "error_code": "INVALID_EMAIL", "error_message": "email 'bad' is not a valid address", "raw_data": "..."}]}`
- **Errors:** `401` (unauthenticated), `404` (missing or other-owned job)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/imports/7/errors?limit=20&offset=0"
```

#### POST /api/v1/imports/{job_id}/retry

- **Authentication:** Bearer token
- **Path param:** `job_id` (integer)
- **Success:** `202` — `ImportJobDetail` (job requeued as `pending`)
- **Errors:** `401` (unauthenticated), `404` (missing or other-owned job), `409` (job is not in `failed` state)
- **curl:**
```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/imports/7/retry
```

#### GET /api/v1/customers

- **Authentication:** Bearer token
- **Query params:** `limit` (1-100, default 20), `offset` (default 0)
- **Success:** `200` — `{"items": [...], "total": 5, "limit": 20, "offset": 0}` where each item has `id`, `owner_id`, `external_id`, `name`, `email`, `phone`, `created_at`, `updated_at`
- **Errors:** `401` (unauthenticated)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/customers?limit=20&offset=0"
```

#### GET /api/v1/customers/{customer_id}

- **Authentication:** Bearer token
- **Path param:** `customer_id` (integer)
- **Success:** `200` — `{"id": 1, "owner_id": 1, "external_id": "1", "name": "Alice", "email": "alice@example.com", "phone": "+1-555-0101", "created_at": "...", "updated_at": "..."}`
- **Errors:** `401` (unauthenticated), `404` (missing or other-owned customer)
- **curl:**
```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/customers/1
```

#### GET /health

- **Authentication:** None
- **Success:** `200` — `{"status": "ok"}`
- **Type:** process liveness probe (does NOT check database connectivity)
- **curl:**
```bash
curl http://127.0.0.1:8000/health
```

#### GET /health/ready

- **Authentication:** None
- **Success:** `200` — `{"status": "ready", "database": "connected"}`
- **Unavailable:** `503` — `{"status": "not_ready", "database": "unreachable"}` (DB not reachable)
- **Type:** database readiness probe (executes `SELECT 1`)
- **curl:**
```bash
curl http://127.0.0.1:8000/health/ready
```

## CSV import workflow

1. **Upload** — Client sends `POST /api/v1/imports` with a CSV file and optional `Idempotency-Key` header. The API validates the file structurally, computes SHA-256, creates a job in `pending` status, and returns `202` immediately.
2. **Queue** — The job sits in PostgreSQL with `status=pending` and `available_at=now`.
3. **Claim** — The worker polls for pending jobs and claims one with `SELECT ... FOR UPDATE SKIP LOCKED`, setting `status=processing`, `worker_id`, and `lease_expires_at`.
4. **Process** — The worker parses the CSV, validates each row, upserts valid customers on `(owner_id, external_id)`, records per-row results on `(job_id, row_number)`, and renews its lease each batch.
5. **Complete** — After all rows are processed, counters are recomputed from stored rows and the job is marked `completed` (or `failed` if a job-level error exhausts retries).
6. **Check result** — Client polls `GET /api/v1/imports/{job_id}` for progress and `GET /api/v1/imports/{job_id}/errors` for row-level failures.

## CSV format

Required columns: `external_id`, `name`, `email`. Optional: `phone`. Header names are case-insensitive. Duplicate headers are rejected. Every data row must have the same number of fields as the header. File must be non-empty, valid UTF-8, and contain at least one data row. Max size: 5 MB (configurable via `MAX_UPLOAD_SIZE_MB`).

Per-row value validation (invalid email, missing name/external_id) does not reject the upload; those rows are recorded as errors when the worker processes the job. Only structural problems (missing columns, ragged rows, empty file, wrong size) reject the upload with `422`/`413`.

## Background worker

The worker runs as a **separate process** from the API:

```bash
python -m app.workers.run
```

It must not run inside the API process. It connects to the same PostgreSQL database via `DATABASE_URL` and uses `WORKER_*` settings for tuning. The worker requires the same `DATABASE_URL` and `SECRET_KEY` configuration as the API (both loaded from `.env` via `pydantic-settings`).

What the worker does:
1. Claims the oldest pending job using `SELECT ... FOR UPDATE SKIP LOCKED`
2. Processes CSV rows in batches of `WORKER_BATCH_SIZE`, committing per batch
3. Renews its lease each batch (heartbeat) via `renew_lease`
4. Recomputes progress counters and marks the job `completed`
5. Polls again; sleeps `WORKER_POLL_INTERVAL_SECONDS` when no job is available
6. Shuts down gracefully on `SIGTERM`/`SIGINT`, handing an in-progress job back to the queue

**Local testing:** The worker has been tested locally. The Render deployment (free tier) does not support persistent worker processes, so for production processing the worker must run alongside the database or on a separate host.

## Error handling

| HTTP Status | Error | Meaning | Caller action |
|-------------|-------|---------|---------------|
| `401` | Unauthorized | Missing, invalid, or expired token; inactive/nonexistent user | Re-authenticate and retry with a valid token |
| `404` | Not Found | Job, customer, or resource missing or owned by another user | Verify the ID; do not retry with the same ID |
| `409` | Conflict | Idempotency key reused with different file content, or retry on non-failed job | Use a new key, or wait for retry eligibility |
| `413` | Content Too Large | File exceeds `MAX_UPLOAD_SIZE_MB` | Reduce file size and re-upload |
| `422` | Unprocessable Content | Structural CSV error, missing columns, ragged rows, empty file, or validation failure | Fix the CSV structure and re-upload |
| `500` | Internal Server Error | Unexpected server error | Retry later; report if persistent |

Row-level errors (returned via `GET /api/v1/imports/{job_id}/errors`) use error codes: `EXTERNAL_ID_REQUIRED`, `NAME_REQUIRED`, `EMAIL_REQUIRED`, `INVALID_EMAIL`. These do not block valid rows.

## Testing

Run the full suite against the real PostgreSQL test database:

```bash
pytest
```

`tests/conftest.py` sets `DATABASE_URL` to `csv_import_service_test` on port 5433, requires `SECRET_KEY`, and recreates the schema before every test for isolation.

The test database (port 5433) is separate from the application database (port 5432). Tests do not use the production database.

| File | Tests | Focus |
|------|-------|-------|
| `test_auth.py` | 15 | Registration, login, `/me`, failure modes, isolation |
| `test_imports.py` | 20 | Upload, structural validation, idempotency, concurrency |
| `test_worker.py` | 5 | Job claiming, valid/invalid rows, counters, idempotent reprocessing |
| `test_worker_reliability.py` | 9 | Leases, renewal, reclamation, retries, max attempts, graceful shutdown, crash recovery |
| `test_endpoints.py` | 11 | Job list/detail/errors/retry, customer list/detail, pagination, isolation, 401 |

**Total: 60 passed** (stable across repeated runs; 3 non-fatal tooling warnings).

A real-subprocess crash-recovery test proves that a SIGKILLed worker's job is reclaimed and completed by a second worker without duplicates or lost rows.

## Deployment

- **FastAPI web service** — deployed on Render (free tier) at https://csv-import-api-hur3.onrender.com. Serves the API and handles uploads. Swagger docs at `/docs`.
- **Background worker** — tested locally; requires a separate always-on process for production processing. Render free tier does not support persistent workers.
- **PostgreSQL database** — persistent, migrations applied via `alembic upgrade head`.

When deployed together, the API and worker must connect to the same PostgreSQL database. Configure `DATABASE_URL`, `SECRET_KEY`, and `WORKER_*` variables via the environment; never commit `.env`.

## Design decisions

- **PostgreSQL as job queue**: Using the database as the queue (with `SKIP LOCKED`) avoids adding Redis/RabbitMQ and keeps the system simple. The database is already the source of truth for jobs and results.
- **Separate worker process**: The worker runs independently of the API so that long-running CSV processing does not block HTTP requests or tie up API server resources.
- **Leases over heartbeats-only**: Leases provide a safety net for crashed or hung workers. A worker that stops renewing its lease has its job reclaimed by another worker.
- **Per-batch commits**: Each batch is committed independently so that a crash mid-job preserves already-processed rows. Reprocessing is idempotent via upserts.
- **Content-derived idempotency key**: When no `Idempotency-Key` header is provided, the key is derived from the file's SHA-256 so re-uploading the same file returns the same job. This trades off the ability to intentionally re-upload a byte-identical file as a new job.
- **JWT over sessions**: Stateless tokens avoid server-side session storage and work naturally with the separate worker process.

## Limitations and known issues

- The Render free tier does not support persistent background worker processes. The worker must run on a separate host or alongside the database for production processing.
- No dead-letter queue or alerting for terminally failed jobs. Failed jobs remain in `failed` status until manually retried via the retry endpoint.
- No rate limiting on authentication or upload endpoints.
- No CORS middleware configured (backend-only API; add if a browser frontend is introduced).
- The worker processes one job at a time per instance. Scaling requires running multiple worker processes.
- No automated CI/CD pipeline; tests are run locally.
- `SECRET_KEY` and `DATABASE_URL` must be provided via environment; the service will not start without them.

## Troubleshooting

- **Database connection failures**: Verify `DATABASE_URL` is correct and PostgreSQL is running. Check that the role and database exist. Ensure the port matches (default 5432 for the app, 5433 for tests).
- **Missing environment variables**: The service will not start without `DATABASE_URL` and `SECRET_KEY`. Copy `.env.example` to `.env` and fill in values.
- **Migration errors**: Run `alembic current` to check the applied revision. Run `alembic upgrade head` to apply pending migrations. Ensure the database exists before migrating.
- **Dependency installation issues**: Use a fresh virtual environment. Run `pip install -r requirements.txt`. Python 3.10.12 is the tested version. Other versions may work but have not been verified.
- **Authentication failures**: Verify the token is passed as `Authorization: Bearer <token>`. Tokens expire after `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30). Re-login to get a new token.
- **Worker not processing jobs**: Ensure the worker process is running (`python -m app.workers.run`). Check that `DATABASE_URL` points to the same database as the API. Check worker logs for errors.
- **CSV validation failures**: Ensure the CSV has required columns (`external_id`, `name`, `email`), consistent field counts, valid UTF-8, and at least one data row. Max file size is 5 MB by default.
- **Tests failing to connect**: `tests/conftest.py` uses `csv_import_service_test` on port 5433. Ensure a local PostgreSQL instance is running on that port with a `ticketadmin` role and the `csv_import_service_test` database.

## Example API usage

```bash
# Register
curl -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'

# Login
curl -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123"}'
# → 200 { "access_token":"eyJ...","token_type":"bearer" }

# Upload a CSV
TOKEN="eyJ..."
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: batch-2024-01-15" \
  -F "file=@customers.csv;type=text/csv"
# → 202 { "id":7,"status":"pending","total_rows":3,"reused":false }

# Check job status
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/imports/7

# Check row errors
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/api/v1/imports/7/errors

# List customers
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/customers?limit=20&offset=0"
```

## Reviewer verification checklist

- [ ] Public API URL is reachable and `/health` returns `{"status":"ok"}`
- [ ] Registration and login return `201`/`200`; protected endpoints return `401` without credentials
- [ ] CSV upload returns `202 Accepted` immediately (does not wait for processing)
- [ ] Separate worker process processes the uploaded job independently (verified locally; production worker not deployed)
- [ ] Repeated upload with the same key + same file returns the same job (`reused: true`)
- [ ] Same key + different file returns `409`
- [ ] Invalid rows are recorded with error codes/messages; valid rows are imported
- [ ] Multiple workers cannot claim the same job simultaneously
- [ ] Worker crash + restart resumes the job without duplicates or lost rows
- [ ] Users cannot access other users' jobs, errors, or customers (`404`)
- [ ] Pagination works on jobs, errors, and customers
- [ ] `POST /api/v1/imports/{job_id}/retry` requeues only `failed` jobs
- [ ] 60 tests pass against real PostgreSQL
- [ ] README, architecture, ERD, failure-recovery and API-examples docs present
- [ ] No secrets committed to GitHub

## Documentation

- [Architecture](docs/architecture.md)
- [Database ERD](docs/database-erd.md)
- [Failure recovery](docs/failure-recovery.md)
- [API examples](docs/api-examples.md)

## License

No license file is present in the repository. Add one if you intend to distribute or open-source the project.

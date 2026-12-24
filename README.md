# Background CSV Import Service

A FastAPI backend that lets authenticated users upload CSV files of customer records. Uploads return `202 Accepted` immediately and a separate worker process imports the rows in the background, with crash recovery, retries, and idempotent job creation.

Live API: https://csv-import-api-hur3.onrender.com
Swagger docs: https://csv-import-api-hur3.onrender.com/docs
Health check: https://csv-import-api-hur3.onrender.com/health

## What it does

Users register, log in, and get a JWT. They upload a CSV file; the API persists the raw CSV and queues a background job, then responds right away. A separate worker process claims jobs from PostgreSQL, validates each row, upserts valid customers, records per-row errors for invalid rows, and updates progress counters. Jobs are leased so that if a worker crashes, another worker can reclaim and resume the job without duplicating data.

## Main features

- User registration and login with Argon2id password hashing and HS256 JWT tokens
- CSV upload returns `202 Accepted` immediately; processing happens in a separate worker
- Structural validation on upload (required columns `external_id`, `name`, `email`; consistent field counts; max 5 MB)
- Row-level validation deferred to the worker (invalid rows recorded with error codes, valid rows still imported)
- Idempotent uploads: `Idempotency-Key` header is optional — when omitted the key is derived from the file's SHA-256 (`sha256:<content_sha256>`)
- Safe job claiming with `SELECT ... FOR UPDATE SKIP LOCKED` so concurrent workers never claim the same job
- Worker leases and heartbeats; expired leases are reclaimed by another worker
- Exponential backoff retries with a configurable max attempts before terminal failure
- Strict ownership: every private endpoint derives ownership from the verified JWT
- Paginated job, error, and customer listings with no cross-user access

## Technology stack

| Layer | Technology |
|-------|-----------|
| Web framework | FastAPI 0.162.5 |
| Database | PostgreSQL 14 |
| ORM | SQLAlchemy 2.0.59 (sync, psycopg2) |
| Migrations | Alembic 1.20.1 |
| Validation | Pydantic 2.14.4 |
| Password hashing | Argon2id (argon2-cffi) |
| Tokens | python-jose HS256 JWT |
| Testing | Pytest 9.2.0 + HTTPX |

## Architecture

The API and worker are separate processes sharing one PostgreSQL database. The API handles authentication, upload, and job management. The worker polls the database for pending jobs, claims them with row-level locks, processes rows in batches, and commits per batch. PostgreSQL acts as the durable job queue and source of truth for idempotency, leases, and counters.

See [docs/architecture.md](docs/architecture.md) and [docs/database-erd.md](docs/database-erd.md) for details.

## Project structure

```
background-csv-import-service/
├── app/
│   ├── main.py              # FastAPI entrypoint
│   ├── database.py          # Engine, session, Base, get_db()
│   ├── core/                # config, security (Argon2id + JWT), dependencies (HTTPBearer)
│   ├── models/              # user, import_job, import_row, customer
│   ├── routers/             # auth, imports, customers
│   ├── schemas/             # Pydantic request/response models
│   ├── services/            # auth logic, CSV parsing, idempotent job creation
│   └── workers/             # processor (claim, process, lease, retry), run (entrypoint)
├── migrations/              # Alembic (single migration: 71c759b0ec4b)
├── docs/                    # architecture, ERD, failure-recovery, API examples
├── tests/                   # 60 tests against real PostgreSQL
├── .env.example             # environment template
├── requirements.txt
└── README.md
```

## Database design

Four tables: `users`, `import_jobs`, `import_rows`, `customers`.

- `import_jobs` — the job queue. Status lifecycle: `pending` → `processing` → `completed` (or `failed`). Has `UNIQUE(owner_id, idempotency_key)` for idempotency, leases (`lease_expires_at`, `worker_id`), attempt counters, and progress fields.
- `customers` — upserted on `(owner_id, external_id)` to prevent duplicates on reprocessing.
- `import_rows` — per-row results, unique on `(job_id, row_number)`.

See [docs/database-erd.md](docs/database-erd.md) for the full ERD.

## Authentication and security

- Registration validates email format and password policy (8+ chars, uppercase, lowercase, digit). Passwords hashed with Argon2id.
- Login verifies against the hash. Unknown email, wrong password, and inactive account all return the same `401` to avoid leaking account existence.
- JWT tokens (HS256) carry `sub` (user id), `type`, `iat`, `exp`. Missing or invalid tokens return `401`.
- Ownership is derived exclusively from the verified JWT — never from client-supplied IDs.
- `SECRET_KEY` and `DATABASE_URL` come from the environment only (no defaults, never committed).

## Installation and setup

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Copy environment template and fill in real values
cp .env.example .env

# 4. Create the database and role (adjust to your environment)
createdb -h 127.0.0.1 -p 5432 -U ticketadmin csv_import_service
createdb -h 127.0.0.1 -p 5432 -U ticketadmin csv_import_service_test

# 5. Apply migrations
alembic upgrade head

# 6. Start the API
uvicorn app.main:app --host 127.0.0.1 --port 8000

# 7. In a separate terminal, start the worker
python -m app.workers.run
```

Interactive API docs: http://127.0.0.1:8000/docs

## Environment variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | Yes | — | PostgreSQL connection string |
| `SECRET_KEY` | Yes | — | JWT signing secret |
| `APP_ENV` | No | `development` | Environment label |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `30` | JWT lifetime in minutes |
| `MAX_UPLOAD_SIZE_MB` | No | `5` | Max CSV upload size |
| `WORKER_POLL_INTERVAL_SECONDS` | No | `1.0` | Worker poll interval |
| `WORKER_BATCH_SIZE` | No | `100` | Rows per batch/commit |
| `WORKER_LEASE_SECONDS` | No | `30` | Lease duration |
| `WORKER_RETRY_BASE_SECONDS` | No | `2` | Retry backoff base |

## API endpoints

All private endpoints require `Authorization: Bearer <access_token>`.

**Auth:** `POST /api/v1/auth/register` (201), `POST /api/v1/auth/login` (200), `GET /api/v1/auth/me` (200)

**Imports:** `POST /api/v1/imports` (202), `GET /api/v1/imports` (200), `GET /api/v1/imports/{job_id}` (200), `GET /api/v1/imports/{job_id}/errors` (200), `POST /api/v1/imports/{job_id}/retry` (202)

**Customers:** `GET /api/v1/customers` (200), `GET /api/v1/customers/{id}` (200)

**Health:** `GET /health` (200)

See [docs/api-examples.md](docs/api-examples.md) for curl examples.

## Idempotency

Send an `Idempotency-Key` header to make uploads idempotent. The same key with the same file returns the original job (`reused: true`); the same key with different content returns `409 Conflict`. If the header is omitted, the key is derived from the file's SHA-256, so re-uploading the same file from the same user returns the same job. Correctness under concurrency comes from the `UNIQUE(owner_id, idempotency_key)` constraint plus IntegrityError recovery.

## Testing

Run the full suite against the real PostgreSQL test database:

```bash
pytest
```

Results (verified):

| File | Tests | Focus |
|------|-------|-------|
| `test_auth.py` | 15 | Registration, login, `/me`, failure modes |
| `test_imports.py` | 20 | Upload, validation, idempotency, concurrency |
| `test_worker.py` | 5 | Job claiming, valid/invalid rows, counters |
| `test_worker_reliability.py` | 9 | Leases, reclamation, retries, crash recovery |
| `test_endpoints.py` | 11 | Job/customer endpoints, pagination, isolation |

**Total: 60 passed** (stable across repeated runs; 3 non-fatal tooling warnings).

A real-subprocess crash-recovery test proves that a SIGKILLed worker's job is reclaimed and completed by a second worker without duplicates or lost rows. See [docs/failure-recovery.md](docs/failure-recovery.md).

## Deployment

- **FastAPI web service** — deployed on Render (free tier) at https://csv-import-api-hur3.onrender.com. Serves the API, handles uploads, Swagger docs at `/docs`.
- **Background worker** — tested locally; requires a separate always-on process for production processing. Render free tier does not support persistent workers, so run it alongside the database or on a separate host.
- **PostgreSQL database** — persistent, migrations applied via `alembic upgrade head`.

Both services connect to the same database. Configure `DATABASE_URL`, `SECRET_KEY`, and `WORKER_*` variables via the environment; never commit `.env`.

See [docs/failure-recovery.md](docs/failure-recovery.md) for crash recovery and retry details.

## Documentation

- [Architecture](docs/architecture.md)
- [Database ERD](docs/database-erd.md)
- [Failure recovery](docs/failure-recovery.md)
- [API examples](docs/api-examples.md)

## Reviewer checklist

- [ ] Public API URL is reachable and `/health` returns `{"status":"ok"}`
- [ ] Registration and login return `201`/`200`; protected endpoints return `401` without credentials
- [ ] CSV upload returns `202 Accepted` immediately
- [ ] Separate worker process processes the uploaded job independently
- [ ] Repeated upload with same key + same file returns the same job (`reused: true`)
- [ ] Same key + different file returns `409`
- [ ] Invalid rows are recorded with error codes; valid rows are imported
- [ ] Multiple workers cannot claim the same job simultaneously
- [ ] Worker crash + restart resumes without duplicates or lost rows
- [ ] Users cannot access other users' jobs, errors, or customers (`404`)
- [ ] 60 tests pass against real PostgreSQL
- [ ] No secrets committed to GitHub

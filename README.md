# Background CSV Import Service

A reliable background CSV import service built with **FastAPI**, **PostgreSQL**,
**SQLAlchemy 2.x**, and **Python**. It is designed around a durable job model so
large CSV uploads can be processed by a background worker without blocking the
API request (the worker itself is added in a later phase and runs separately).

This repository implements the **database layer (Phase 2)**, the **authentication
system (Phase 3)**, and **CSV upload with idempotency (Phase 4)**.

## Tech stack

- FastAPI 0.162
- SQLAlchemy 2.0.59 (sync, psycopg2)
- Alembic 1.20 (migrations)
- PostgreSQL 14
- Pydantic 2 + pydantic-settings
- Argon2 (argon2-cffi) for password hashing
- python-jose for JWT (HS256)

## Features implemented so far

### Phase 2 — Database
- `users`, `import_jobs`, `import_rows`, `customers` tables with constraints and indexes.
- Case-insensitive unique email via a normalized `email_lower` column.
- `UNIQUE(owner_id, idempotency_key)` on import jobs (idempotency).
- `UNIQUE(owner_id, external_id)` on customers.
- Initial Alembic migration `71c759b0ec4b`.

### Phase 3 — Authentication
- `POST /api/v1/auth/register` — create a user (Argon2 hash, never returned).
- `POST /api/v1/auth/login` — verify credentials, return a signed JWT.
- `GET /api/v1/auth/me` — return the current user's safe profile (Bearer token).

### Phase 4 — CSV upload and idempotency
- `POST /api/v1/imports` — authenticated multipart upload returning `202 Accepted`.
- Validates CSV **structure** only: required columns `external_id`, `name`, `email`
  (optional `phone`), non-empty, valid UTF-8, consistent field counts, at least one
  data row. Per-row *value* errors are deferred to the worker (Phase 5), not rejected here.
- Enforces a 5 MB maximum (`413`) and stores the SHA-256 of the raw bytes.
- Stores the CSV durably in `import_jobs.source_content` and creates a `pending` job.
  No customer processing happens in the request; the separate worker handles that later.
- Idempotency via `Idempotency-Key` and `UNIQUE(owner_id, idempotency_key)`:
  same user + key + file returns the existing job (`reused: true`), same user + key +
  different file returns `409`, and concurrent duplicates are resolved by the unique
  constraint plus transaction recovery (not a lookup alone).
- Ownership is derived exclusively from the authenticated user.

## Configuration

Copy `.env.example` to `.env` and fill in real values. `.env` is gitignored.

Required:

- `DATABASE_URL` — PostgreSQL connection string.
- `SECRET_KEY` — JWT signing secret. Generate with:
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`

Optional (with defaults):

- `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30)
- `APP_ENV` (default development)
- `MAX_UPLOAD_SIZE_MB` (default 5, enforced by the upload endpoint)

`SECRET_KEY` has **no default** and must be provided via the environment; a
weak committed default is intentionally not supported.

## Setup

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # then edit DATABASE_URL and SECRET_KEY

alembic upgrade head      # apply migrations
uvicorn app.main:app --reload
```

Interactive docs: http://127.0.0.1:8000/docs

## API

### Register

`POST /api/v1/auth/register`

```json
{ "email": "user@example.com", "password": "SecurePass123" }
```

- Password policy: at least 8 characters, with an uppercase letter, a lowercase
  letter, and a digit.
- Email is normalized (trimmed + lowercased).
- `201 Created` returns safe user fields (`id`, `email`, `is_active`, `created_at`).
- `409 Conflict` if the email is already registered.
- `422 Unprocessable Entity` for invalid email or weak password.

### Login

`POST /api/v1/auth/login`

```json
{ "email": "user@example.com", "password": "SecurePass123" }
```

- `200 OK` returns `{ "access_token": "...", "token_type": "bearer" }`.
- `401 Unauthorized` for unknown email, wrong password, or inactive account
  (the response is identical to avoid revealing which case occurred).

### Current user

`GET /api/v1/auth/me` with header `Authorization: Bearer <token>`

- `200 OK` returns the safe profile of the authenticated user.
- `401 Unauthorized` if the token is missing, malformed, has an invalid
  signature, is expired, or refers to a nonexistent/inactive user.

### Import a CSV

`POST /api/v1/imports` with headers `Authorization: Bearer <token>` and
`Idempotency-Key: <key>`, and `multipart/form-data` with a `file` part.

```bash
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer <token>" \
  -H "Idempotency-Key: order-batch-1" \
  -F "file=@customers.csv"
```

- `202 Accepted` returns the job (`id`, `status` = `pending`, `total_rows`,
  `content_sha256`, `idempotency_key`, `reused`). The CSV is stored and the job
  is queued; no customer rows are processed in this request.
- `401 Unauthorized` if missing/invalid token; `422` if the `Idempotency-Key`
  header is missing or the CSV is structurally invalid (missing required columns,
  ragged rows, empty); `413` if the file exceeds 5 MB.
- `409 Conflict` if the same user reuses the key with a **different** file.
- Re-sending the same user + key + same file returns the existing job with
  `reused: true` and creates no new job.

CSV must contain the columns `external_id`, `name`, `email`; `phone` is optional.

## Authentication flow (simple)

1. **Register**: the password is hashed with Argon2id and only the hash is
   stored. The plain password is never kept.
2. **Login**: the submitted password is checked against the stored Argon2 hash.
   On success the server creates a JWT containing the user id (`sub`), a token
   type (`access`), and an expiry (`exp`), signed with `SECRET_KEY` using HS256.
3. **Protected request**: the client sends `Authorization: Bearer <token>`.
   The server verifies the signature and expiry, then loads the user from the
   database and checks it is active. Identity always comes from the verified
   token — never from a client-supplied id.

## Idempotency and concurrency design (simple)

- The database constraint `UNIQUE(owner_id, idempotency_key)` is the source of
  truth. An upload first looks up the key as a fast path, but correctness under
  simultaneous requests comes from the unique constraint: if two requests insert
  at once, the loser gets an integrity error, rolls back, re-reads the existing
  job, and returns it (same file) or a 409 (different file).
- The upload request only validates structure and persists the raw CSV plus a
  `pending` job. It does not touch customer records — processing is deferred to
  the background worker, which runs as a separate process.

## Security notes

- Passwords: Argon2id hashing; verified with constant-time comparison inside
  Argon2. A dummy hash is checked when an email is unknown to reduce timing
  leaks that reveal account existence.
- Tokens: HS256 with the algorithm pinned on decode, `exp` and `iat` claims,
  and a `type: access` claim. Expired/invalid tokens are rejected with 401.
- Secrets: `SECRET_KEY` and `DATABASE_URL` come from the environment and are
  never committed or returned in responses.
- Errors: responses never include password hashes, secrets, or stack traces.
- Login/registration/import never accept an `owner_id` from the client; ownership
  is derived from the authenticated user.

## Tests

```bash
pytest
```

The suite uses a dedicated test database (`csv_import_service_test`) and cleans
the schema between tests. Current coverage includes: successful registration,
duplicate email (including different casing), invalid email, weak password,
successful login, incorrect password, unknown email, `/auth/me` success and all
failure modes (missing/invalid/expired token, inactive user, nonexistent user),
plus upload tests for valid/empty/malformed/missing-column/oversized CSVs,
missing auth, repeated keys, conflicting keys, user isolation, and concurrent
duplicate requests (HTTP and at the service/transaction level).

## Not yet implemented

- Background worker (job claiming, processing, retries, lease recovery) as a
  separate process from the API.
- Job listing/retry/error endpoints and full reliability behavior.

These are planned for later phases and intentionally not part of this step.

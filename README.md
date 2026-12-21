# Background CSV Import Service

A reliable background CSV import service built with **FastAPI**, **PostgreSQL**,
**SQLAlchemy 2.x**, and **Python**. It is designed around a durable job model so
large CSV uploads can be processed by a background worker without blocking the
API request (the worker and upload endpoints are added in later phases).

This repository currently implements the **database layer (Phase 2)** and the
**authentication system (Phase 3)**.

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

## Configuration

Copy `.env.example` to `.env` and fill in real values. `.env` is gitignored.

Required:

- `DATABASE_URL` — PostgreSQL connection string.
- `SECRET_KEY` — JWT signing secret. Generate with:
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`

Optional (with defaults):

- `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30)
- `APP_ENV` (default development)
- `MAX_UPLOAD_SIZE_MB` (default 5, used by the later upload phase)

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

## Security notes

- Passwords: Argon2id hashing; verified with constant-time comparison inside
  Argon2. A dummy hash is checked when an email is unknown to reduce timing
  leaks that reveal account existence.
- Tokens: HS256 with the algorithm pinned on decode, `exp` and `iat` claims,
  and a `type: access` claim. Expired/invalid tokens are rejected with 401.
- Secrets: `SECRET_KEY` and `DATABASE_URL` come from the environment and are
  never committed or returned in responses.
- Errors: responses never include password hashes, secrets, or stack traces.
- Login/registration never accept an `owner_id` from the client; ownership is
  derived from the authenticated user.

## Tests

```bash
pytest
```

The suite uses a dedicated test database (`csv_import_service_test`) and cleans
the schema between tests. Current coverage includes: successful registration,
duplicate email (including different casing), invalid email, weak password,
successful login, incorrect password, unknown email, `/auth/me` success and all
failure modes (missing/invalid/expired token, inactive user, nonexistent user).

## Not yet implemented

- CSV upload endpoint and idempotency handling.
- Background worker (job claiming, processing, retries, lease recovery).
- Job listing/retry/error endpoints and full reliability behavior.

These are planned for later phases and intentionally not part of this step.

# Architecture

This document describes the overall architecture of the Background CSV Import
Service: an API (FastAPI) that queues work, a PostgreSQL database that acts as
the durable job queue, and an independent background worker that processes jobs.

## Overview

The service is split into two independent processes that share one PostgreSQL
database:

1. **Web API (FastAPI)** — handles user authentication and CSV uploads, and
   exposes job/customer status endpoints. Uploads return immediately (`202`);
   the API does **not** process CSV rows inside the HTTP request.
2. **Background worker** — a separate process (`python -m app.workers.run`) that
   polls PostgreSQL for pending jobs, processes them, and updates their state.

**PostgreSQL is the durable job queue.** Both processes connect to the same
database; neither holds work in memory. This means the API and worker can restart
or crash independently without losing queued work.

```
┌──────────────┐      ┌──────────────┐      ┌──────────────────┐
│  API Client  │──▶  │ FastAPI API  │──▶   │  PostgreSQL 14   │
│              │      │ (fastapi)    │      │  users / import_jobs / import_rows / customers
└──────────────┘      └──────┬───────┘      └────────▲─────────┘
                            │ authenticate, queue    │ claim (SKIP LOCKED)
                            │ jobs                    │
                            ▼                        │
                    ┌──────────────────┐              │
                    │ Background Worker│──────────────┘
                    │ (app.workers.run)│
                    └──────────────────┘
```

## Component responsibilities

### FastAPI web service (`app/main.py`, `app/routers/`, `app/services/`)
- **Authentication** (`app/routers/auth.py`, `app/services/auth.py`, `app/core/security.py`):
  register/login issue JWTs; `/me` returns the safe profile.
- **Upload** (`app/routers/imports.py:create_import`, `app/services/csv.py`):
  validates CSV structure, stores the raw CSV in `import_jobs.source_content`,
  records SHA-256, and inserts a `pending` job. It returns `202` immediately.
- **Job/customer status** (`app/routers/imports.py`, `app/routers/customers.py`):
  read-only views filtered by the authenticated user. Ownership always comes from
  the verified JWT; missing/other-owned resources return `404`.
- **Idempotency** (`app/services/imports.py`): creates a job keyed by
  `(owner_id, idempotency_key)`; returns the existing job on replay or `409` on
  conflict.
- **No processing**: the API never writes `customers` or computes row results.
  It only queues jobs.

### Background worker (`app/workers/run.py`, `app/workers/processor.py`)
- **Claims** the oldest claimable job atomically using
  `SELECT ... FOR UPDATE SKIP LOCKED` (never blocks, never double-claims).
- **Leases**: on claim it sets `lease_expires_at`, `worker_id`, `started_at`, and
  increments `attempt_count`.
- **Heartbeat**: before each batch commit it renews its lease; if it lost the
  lease it raises `LeaseLostError` and stops processing that job.
- **Processing**: parses the stored CSV, validates each row, upserts valid
  customers and per-row results in batches, committing per batch.
- **Finalization**: recomputes `processed_rows/successful_rows/failed_rows` from
  stored rows and marks the job `completed`.
- **Reclamation**: expired leases are reset to `pending` (or terminally `failed`
  at max attempts) before claiming.
- **Retries**: on job-level errors it requeues with exponential backoff or marks
  `failed` at `max_attempts`.
- **Graceful shutdown**: on `SIGTERM`/`SIGINT` it finishes/stops between batches
  and hands an in-progress job back to `pending`.

### PostgreSQL (`app/database.py`)
- Session/engine; synchronous psycopg2 driver.
- Provides the durable storage and the locking primitives used by the worker
  (`FOR UPDATE SKIP LOCKED`).
- Enforces all uniqueness constraints (idempotency, customer, row) at the
  database level.

### Cross-process independence
The API and worker share no in-memory state. A job is "owned" by the database
(`import_jobs.status`, `worker_id`, `lease_expires_at`), not by a process. This
is why a worker can be restarted, scaled, or killed safely.

## How a job moves from upload to completion

1. Client uploads CSV + `Idempotency-Key`.
2. API validates structure and SHA-256 hashes it.
3. API inserts a `pending` job (idempotency enforced by unique constraint).
4. API returns `202` with the job id — request ends.
5. Worker polls; claims the job with `SKIP LOCKED` (sets `processing`, lease,
   `attempt_count`).
6. Worker parses the CSV, processes rows in batches:
   - Valid row → upsert customer on `(owner_id, external_id)`, upsert
     `import_row` on `(job_id, row_number)` with `status=success` and the
     customer id.
   - Invalid row → upsert `import_row` with `status=failed`, error code/message.
7. After each batch the worker renews its lease (heartbeat) and commits.
8. When all rows are processed, the worker recomputes counters and marks the
   job `completed`, clearing its lease.
9. Clients poll `GET /api/v1/imports/{id}` and
   `GET /api/v1/imports/{id}/errors` to see progress and failures.

If the worker dies mid-job: its lease expires, `claim_next_job` reclaims the
job (incrementing attempts) and another worker resumes. Committed batches are
preserved; reprocessing is idempotent.

## How multiple workers coordinate

Multiple workers run concurrently. Each claim uses:

```sql
SELECT ... FROM import_jobs
WHERE status = 'pending' AND available_at <= now()
ORDER BY id
LIMIT 1
FOR UPDATE SKIP LOCKED;
```

`SKIP LOCKED` lets a worker skip rows another worker has locked, so N workers
claim N distinct jobs without blocking each other. After committing the claim,
the job is `processing`, so it cannot be claimed again. Leases and reclamation
handle the case where a claimed job's owner dies.

## Why `FOR UPDATE SKIP LOCKED`

- **Atomic claim**: the row lock is held only for the claim transaction.
- **No blocking**: a worker claiming while another holds the lock skips that row
  instead of waiting, so workers scale horizontally.
- **Exactly-once claim**: because the claim commits before processing and moves
  the job to `processing`, the same job cannot be claimed twice concurrently.
- **Reclamation on lease expiry**: crashed/locked jobs are reclaimed after their
  lease expires.

## Why database upserts are used

Upserts (`INSERT ... ON CONFLICT DO UPDATE` via PostgreSQL) make reprocessing
idempotent at the data layer:

- Customers: `ON CONFLICT (owner_id, external_id) DO UPDATE` — re-processing the
  same CSV updates rather than duplicating customers.
- Import rows: `ON CONFLICT (job_id, row_number) DO UPDATE` — a retry replaces
  the row result instead of creating a duplicate.
- Counters are recomputed from `import_rows` after processing, so they cannot
  drift or double-count on resume.

These constraints plus upserts mean the system tolerates retries and replays
without losing or duplicating data.

## Authentication and ownership

- Access is stateless via HS256 JWTs signed with `SECRET_KEY`.
- Tokens carry `sub` (user id), `type=access`, `iat`, `exp`.
- `get_current_user` verifies signature/expiry/type, loads the user, and rejects
  inactive/nonexistent users.
- Every private endpoint filters by the authenticated user id; client-supplied
  `owner_id` is never trusted. Missing/other-owned resources return `404`.

## Design notes

- The API is stateless per-request; the database is the source of truth.
- The worker does not import FastAPI or run inside web workers; it is a separate
  process.
- Row-level business validation is intentionally deferred to the worker so that
  uploads only reject structural problems (fast, reusable), while invalid values
  are reported as per-row errors.

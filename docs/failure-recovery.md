# Failure Recovery & Reliability

This document explains how the worker handles crashes, lease expiry, retries,
and duplicate prevention. All mechanics are implemented in
`app/workers/processor.py` and `app/workers/run.py` and are covered by
real-PostgreSQL integration tests (including a genuine subprocess
crash/restart test). Numbers in the test-results section are verified test
outcomes, not production benchmarks.

## Core ideas

- PostgreSQL is the source of truth for job state; neither the API nor the
  worker holds work in memory.
- A job has a **lease**: a time window during which the claiming worker is
  allowed to process it.
- If the worker dies, the lease expires and another worker **reclaims** the job.
- Processing is **idempotent** (upserts), so reclaiming/resuming never duplicates
  customers or row results.

## Job lease

On claim, the worker sets on the job:

- `status = 'processing'`
- `worker_id = <worker>`
- `lease_expires_at = now + WORKER_LEASE_SECONDS` (default 30s)
- `started_at` (if first)
- `attempt_count += 1`

The lease bounds how long a worker may process a job without refreshing it.

## Heartbeat (lease renewal)

Before each batch commit, `renew_lease` runs:

```sql
UPDATE import_jobs
SET lease_expires_at = now + WORKER_LEASE_SECONDS
WHERE id = :id AND worker_id = :worker AND status = 'processing';
```

If it updates 0 rows, this worker no longer owns a live lease → `LeaseLostError`,
and it abandons the job (rolls back the current batch). This prevents a stale
worker from finalizing work another worker has already reclaimed.

## Lease expiry and reclamation

A worker that crashes/hangs leaves its job `processing` with an expired lease.
On the next claim cycle, `claim_next_job` first reclaims expired leases:

1. Expired lease AND `attempt_count < max_attempts` → set `status='pending'`,
   `available_at=now`, clear `worker_id`/`lease_expires_at`. The job is
   resumable.
2. Expired lease AND `attempt_count >= max_attempts` → set `status='failed'`
   (terminal) with `last_error`.

Then it claims the oldest claimable job (`status='pending'`, `available_at<=now`)
with `FOR UPDATE SKIP LOCKED` and increments `attempt_count`.

Because reclamation only resets to `pending` (not double-counting a failed
attempt beyond the limit), a job is never lost and never processed beyond
`max_attempts` in one cycle.

## Retry counters and maximum attempts

- `attempt_count` increments on every claim (including reclaimed jobs).
- `max_attempts` defaults to 3 (per job), configurable via the model/row.
- A job-level processing error (`handle_processing_error`) retries while
  `attempt_count < max_attempts`, else marks `failed`.

## Exponential backoff

On a job-level error with attempts remaining:

```text
available_at = now + WORKER_RETRY_BASE_SECONDS * 2^(attempt_count - 1)
```

Default base is 2s, so attempt 1 retries after ~2s, attempt 2 after ~4s, etc.
The job stays `pending` with a future `available_at`; the worker skips it until
then.

### Manual retry vs automatic retry

- **Automatic retry** (worker): only while `attempt_count < max_attempts`, then
  terminal `failed`. The worker never loops forever on its own.
- **Manual retry** (`POST /api/v1/imports/{job_id}/retry`): only a `failed` job
  is eligible. It resets `attempt_count` to 0 and requeues as `pending` — an
  explicit operator action that starts a **fresh attempt cycle**. The worker
  still enforces `max_attempts` within that new cycle, so manual retry is a
  bounded override, not an infinite loop.

## Graceful shutdown

The worker listens for `SIGTERM`/`SIGINT` and sets a stop flag. `process_job`
checks the flag between batches:

- If set, it stops (finishing/aborting the current batch's state) and calls
  `_release_for_handoff`, setting the job back to `pending`, clearing the lease
  and worker id, with `last_error` noting the graceful handoff. Another worker
  can resume immediately (no wait for lease expiry).
- If shutdown arrives mid-batch, the current batch is committed/aborted
  transactionally; any committed batches remain (idempotent on resume).

## What happens when a worker crashes

1. Worker is killed (e.g. SIGKILL / power loss) mid-processing.
2. Its job remains `processing` with a lease that will expire.
3. After `WORKER_LEASE_SECONDS`, the next claim cycle reclaims it:
   - attempts remaining → `pending` (resumable), or
   - attempts exhausted → `failed`.
4. Another worker claims and processes the remaining rows (or reprocesses from
   the start — idempotent), recomputing counters and marking `completed`.

Committed batches before the crash are preserved (per-batch commits). Because
customers and import rows are upserted and counters are recomputed, resuming
does not duplicate or lose data.

## How committed batches are preserved

`process_job` commits after each batch (`_process_batch` + `renew_lease` +
`commit`). If a later batch fails or the worker dies, earlier batches remain
committed. On resume, the job is reprocessed idempotently; committed rows are
replaced (upsert) and counters recomputed, so the final state equals a clean
single-pass run.

## How upserts prevent duplicates

- Customers: `INSERT ... ON CONFLICT (owner_id, external_id) DO UPDATE` — the
  same external_id always maps to one customer per owner.
- Import rows: `INSERT ... ON CONFLICT (job_id, row_number) DO UPDATE` — one row
  result per job row, replaced on reprocessing.
- Counters: recomputed via `COUNT(*)` over `import_rows` per job at the end, not
  incremented, so resume cannot double-count.

## Verified crash-recovery test (real subprocess, not mocks)

`tests/test_worker_reliability.py::test_crash_recovery_with_real_worker_restart`:

1. A real worker subprocess (`python -m app.workers.run`) claims a 300-row job
   and commits batches.
2. The worker is **SIGKILLed** mid-job.
3. The real lease expires.
4. A second real worker subprocess starts, reclaims, and completes the job.
5. Final verified state: **200 successful rows, 100 failed rows, 200 customers,
   300 import rows — no duplicates, no lost rows**.

A second test, `test_crash_before_processing_resumes_cleanly`, claims a job and
dies before processing any batch (0 rows committed); the lease expires and a new
worker completes it with correct counts and zero duplicates.

These are actual test results from the integration suite (57 passed), not
production benchmarks or performance claims.

## Limitations / notes

- Leases rely on wall-clock time and `WORKER_LEASE_SECONDS`; a worker that is
  very slow but alive must renew its lease per batch (it does) or be reclaimed
  and reprocessed idempotently.
- `max_attempts` is per attempt cycle; manual retry starts a fresh cycle (by
  design, documented in the API/README).
- Reclamation is opportunistic: a new worker reclaims expired leases on each
  claim cycle; if workers are stopped, recovery resumes when they restart.

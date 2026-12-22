"""Background job processing (Phases 5-6).

Claiming uses PostgreSQL row-level locking:
    SELECT ... FROM import_jobs WHERE status = 'pending' ... FOR UPDATE SKIP LOCKED
so several workers run concurrently and each claims a different job.

Phase 6 adds reliability:
  * Leases: every claim sets lease_expires_at. A worker must renew it between
    batches (heartbeat). If the lease expires (worker crashed/hung), another
    worker reclaims the job.
  * Reclamation: expired leases are reset to pending (or failed at max attempts)
    before claiming, so a crashed job is resumed, never lost.
  * Retries: a job-level processing error retries with exponential backoff while
    attempt_count < max_attempts, then fails terminally.
  * Idempotency: customers upsert on (owner_id, external_id) and import_rows on
    (job_id, row_number), and counters are recomputed from import_rows. So
    reclaiming/resuming a job can never duplicate customers or row results.

Processing is deliberately independent of FastAPI and of the worker loop so it
can be tested on its own against real PostgreSQL.
"""

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.customer import Customer
from app.models.import_job import ImportJob
from app.models.import_row import ImportRow

ROW_SUCCESS = "success"
ROW_FAILED = "failed"

# Row-level validation error codes.
EXTERNAL_ID_REQUIRED = "EXTERNAL_ID_REQUIRED"
NAME_REQUIRED = "NAME_REQUIRED"
EMAIL_REQUIRED = "EMAIL_REQUIRED"
INVALID_EMAIL = "INVALID_EMAIL"

_STATUS_PENDING = "pending"
_STATUS_PROCESSING = "processing"
_STATUS_COMPLETED = "completed"
_STATUS_FAILED = "failed"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LeaseLostError(Exception):
    """Raised when this worker no longer owns the job's live lease."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lease() -> timedelta:
    return timedelta(seconds=settings.WORKER_LEASE_SECONDS)


def _parse_rows(text: str) -> list[tuple[int, str, str, str, str]]:
    """Parse the stored CSV into (row_number, external_id, name, email, phone).

    row_number is 1-based over data rows (the header is not counted). Blank
    lines are skipped, matching the structural validation at upload time.
    """
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return []

    header = [cell.strip().lower() for cell in header]
    index = {name: header.index(name) for name in header}

    def cell(row: list[str], name: str) -> str:
        pos = index.get(name)
        return row[pos].strip() if pos is not None and pos < len(row) else ""

    rows: list[tuple[int, str, str, str, str]] = []
    row_number = 0
    for raw in reader:
        if len(raw) == 0:  # blank line
            continue
        row_number += 1
        rows.append(
            (
                row_number,
                cell(raw, "external_id"),
                cell(raw, "name"),
                cell(raw, "email"),
                cell(raw, "phone"),
            )
        )
    return rows


def _validate_row(
    external_id: str, name: str, email: str
) -> tuple[bool, str | None, str | None]:
    """Return (is_valid, error_code, error_message) for one customer row."""
    if not external_id:
        return False, EXTERNAL_ID_REQUIRED, "external_id is required"
    if not name:
        return False, NAME_REQUIRED, "name is required"
    if not email:
        return False, EMAIL_REQUIRED, "email is required"
    if not _EMAIL_RE.match(email):
        return False, INVALID_EMAIL, f"email {email!r} is not a valid address"
    return True, None, None


def _upsert_customer(
    db: Session,
    owner_id: int,
    external_id: str,
    name: str,
    email: str,
    phone: str | None,
) -> int:
    """Insert or update a customer on (owner_id, external_id); return its id."""
    stmt = pg_insert(Customer).values(
        owner_id=owner_id,
        external_id=external_id,
        name=name,
        email=email,
        phone=phone,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Customer.owner_id, Customer.external_id],
        set_={
            "name": stmt.excluded.name,
            "email": stmt.excluded.email,
            "phone": stmt.excluded.phone,
        },
    )
    db.execute(stmt)
    customer_id = db.execute(
        select(Customer.id).where(
            Customer.owner_id == owner_id,
            Customer.external_id == external_id,
        )
    ).scalar_one()
    return customer_id


def _upsert_row(
    db: Session,
    job_id: int,
    row_number: int,
    external_id: str | None,
    raw_data: str,
    status: str,
    error_code: str | None,
    error_message: str | None,
    customer_id: int | None,
) -> None:
    """Insert or replace the result for one row on (job_id, row_number)."""
    stmt = pg_insert(ImportRow).values(
        job_id=job_id,
        row_number=row_number,
        external_id=external_id,
        raw_data=raw_data,
        status=status,
        error_code=error_code,
        error_message=error_message,
        customer_id=customer_id,
        processed_at=_now(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[ImportRow.job_id, ImportRow.row_number],
        set_={
            "external_id": stmt.excluded.external_id,
            "raw_data": stmt.excluded.raw_data,
            "status": stmt.excluded.status,
            "error_code": stmt.excluded.error_code,
            "error_message": stmt.excluded.error_message,
            "customer_id": stmt.excluded.customer_id,
            "processed_at": stmt.excluded.processed_at,
        },
    )
    db.execute(stmt)


def _process_batch(
    db: Session, owner_id: int, job_id: int, batch: list[tuple]
) -> None:
    for row_number, external_id, name, email, phone in batch:
        raw_data = json.dumps(
            {
                "external_id": external_id,
                "name": name,
                "email": email,
                "phone": phone or None,
            }
        )
        is_valid, error_code, error_message = _validate_row(
            external_id, name, email
        )
        if is_valid:
            customer_id = _upsert_customer(
                db, owner_id, external_id, name, email, phone or None
            )
            _upsert_row(
                db,
                job_id,
                row_number,
                external_id or None,
                raw_data,
                ROW_SUCCESS,
                None,
                None,
                customer_id,
            )
        else:
            _upsert_row(
                db,
                job_id,
                row_number,
                external_id or None,
                raw_data,
                ROW_FAILED,
                error_code,
                error_message,
                None,
            )


def _recompute(db: Session, job_id: int) -> tuple[int, int, int]:
    total = db.execute(
        select(func.count(ImportRow.id)).where(ImportRow.job_id == job_id)
    ).scalar_one()
    successful = db.execute(
        select(func.count(ImportRow.id)).where(
            ImportRow.job_id == job_id, ImportRow.status == ROW_SUCCESS
        )
    ).scalar_one()
    failed = db.execute(
        select(func.count(ImportRow.id)).where(
            ImportRow.job_id == job_id, ImportRow.status == ROW_FAILED
        )
    ).scalar_one()
    return total, successful, failed


def renew_lease(db: Session, job: ImportJob) -> bool:
    """Extend this worker's lease on the job. False if the lease was lost."""
    result = db.execute(
        update(ImportJob)
        .where(
            ImportJob.id == job.id,
            ImportJob.worker_id == job.worker_id,
            ImportJob.status == _STATUS_PROCESSING,
        )
        .values(lease_expires_at=_now() + _lease())
    )
    return result.rowcount == 1


def _release_for_handoff(db: Session, job: ImportJob, message: str) -> None:
    """Gracefully return a job to the pending queue so another worker resumes it."""
    job.status = _STATUS_PENDING
    job.available_at = _now()
    job.worker_id = None
    job.lease_expires_at = None
    job.last_error = message[:1000]
    db.commit()


def claim_next_job(db: Session, worker_id: str) -> ImportJob | None:
    """Reclaim expired leases, then atomically claim the oldest claimable job.

    Reclamation first:
      * expired lease and attempt_count < max_attempts -> back to pending
        (crash recovery; the next claim increments attempt_count),
      * expired lease and attempt_count >= max_attempts -> terminal failed.
    Claiming then uses SELECT ... FOR UPDATE SKIP LOCKED so concurrent workers
    never block on the same row and never claim the same job twice.
    """
    now = _now()

    db.execute(
        update(ImportJob)
        .where(
            ImportJob.status == _STATUS_PROCESSING,
            ImportJob.lease_expires_at.is_not(None),
            ImportJob.lease_expires_at < now,
            ImportJob.attempt_count < ImportJob.max_attempts,
        )
        .values(
            status=_STATUS_PENDING,
            available_at=now,
            worker_id=None,
            lease_expires_at=None,
        )
    )
    db.execute(
        update(ImportJob)
        .where(
            ImportJob.status == _STATUS_PROCESSING,
            ImportJob.lease_expires_at.is_not(None),
            ImportJob.lease_expires_at < now,
            ImportJob.attempt_count >= ImportJob.max_attempts,
        )
        .values(
            status=_STATUS_FAILED,
            worker_id=None,
            lease_expires_at=None,
            last_error=func.coalesce(
                ImportJob.last_error, "max attempts exceeded / lease expired"
            ),
        )
    )

    job = db.execute(
        select(ImportJob)
        .where(
            ImportJob.status == _STATUS_PENDING,
            ImportJob.available_at <= now,
        )
        .order_by(ImportJob.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()
    if job is None:
        db.commit()
        return None

    job.status = _STATUS_PROCESSING
    job.worker_id = worker_id
    job.lease_expires_at = now + _lease()
    job.started_at = job.started_at or now
    job.attempt_count += 1
    db.commit()
    db.refresh(job)
    return job


def process_job(
    db: Session,
    job: ImportJob,
    batch_size: int = 100,
    stop_event=None,
    max_batches: int | None = None,
) -> dict:
    """Process every row of a claimed job and finalize its counters/status.

    Commits per batch and renews the lease each batch (heartbeat). If the lease
    is lost mid-job, raises LeaseLostError without finalizing, so another worker
    can reclaim the job safely. If max_batches is set, stops after that many
    batches and leaves the job processing with its lease (used to simulate an
    abrupt interruption/crash). If stop_event is set between batches, the job
    is gracefully handed back to the pending queue.
    """
    rows = _parse_rows(job.source_content)
    batches_done = 0
    total_batches = (len(rows) + batch_size - 1) // batch_size if batch_size else 0

    for start in range(0, len(rows), batch_size):
        if stop_event is not None and stop_event.is_set():
            _release_for_handoff(db, job, "worker stopped gracefully")
            return {"job_id": job.id, "stopped": True, "batches_done": batches_done}

        batch = rows[start : start + batch_size]
        _process_batch(db, job.owner_id, job.id, batch)
        # Enforce the lease only for an in-flight job: a stale worker must not
        # finalize work another worker has reclaimed. Terminal jobs (e.g. being
        # reprocessed directly) are idempotent via upserts, so no lease applies.
        if job.status == _STATUS_PROCESSING and not renew_lease(db, job):
            db.rollback()
            raise LeaseLostError(f"lease lost while processing job {job.id}")
        db.commit()
        batches_done += 1

        # Simulated abrupt interruption before completion: leave the job
        # processing with its live lease so crash recovery can reclaim it.
        # Only when explicitly capped below the total, so a normal run always
        # falls through to finalization below.
        if (
            max_batches is not None
            and batches_done >= max_batches
            and batches_done < total_batches
        ):
            return {"job_id": job.id, "stopped": False, "crashed": True,
                    "batches_done": batches_done}

    total, successful, failed = _recompute(db, job.id)
    job.processed_rows = total
    job.successful_rows = successful
    job.failed_rows = failed
    job.status = _STATUS_COMPLETED
    job.completed_at = _now()
    job.lease_expires_at = None
    job.last_error = None
    db.commit()

    return {
        "job_id": job.id,
        "stopped": False,
        "total_rows": total,
        "successful_rows": successful,
        "failed_rows": failed,
        "batches_done": batches_done,
    }


def handle_processing_error(db: Session, job_id: int, message: str) -> None:
    """Retry with backoff while attempts remain, else mark terminally failed."""
    job = db.get(ImportJob, job_id)
    if job is None:
        return
    if job.attempt_count < job.max_attempts:
        backoff = settings.WORKER_RETRY_BASE_SECONDS * (2 ** (job.attempt_count - 1))
        job.status = _STATUS_PENDING
        job.available_at = _now() + timedelta(seconds=backoff)
        job.lease_expires_at = None
        job.worker_id = None
        job.last_error = message[:1000]
    else:
        job.status = _STATUS_FAILED
        job.lease_expires_at = None
        job.worker_id = None
        job.last_error = message[:1000]
    db.commit()


__all__ = [
    "claim_next_job",
    "process_job",
    "renew_lease",
    "handle_processing_error",
    "LeaseLostError",
    "ROW_SUCCESS",
    "ROW_FAILED",
    "EXTERNAL_ID_REQUIRED",
    "NAME_REQUIRED",
    "EMAIL_REQUIRED",
    "INVALID_EMAIL",
]
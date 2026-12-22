"""Background job processing (Phase 5).

This module holds the actual import logic and is intentionally independent of
FastAPI and of the worker process loop, so it can be tested on its own.

Claiming uses PostgreSQL row-level locking:
    SELECT ... FROM import_jobs WHERE status = 'pending' ... FOR UPDATE SKIP LOCKED
so several workers can run concurrently and each claims a different job.

Processing is idempotent:
  * customers are upserted on (owner_id, external_id),
  * import_rows are upserted on (job_id, row_number),
so re-processing a job can never duplicate a customer or a row result. Job
counters are recomputed from import_rows at the end rather than incremented,
which keeps reprocessing deterministic.
"""

import csv
import io
import json
import re
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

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

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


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
        processed_at=datetime.now(timezone.utc),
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


def claim_next_job(db: Session, worker_id: str) -> ImportJob | None:
    """Atomically claim the oldest pending job, or return None.

    The row lock is held only for the duration of this transaction; committing
    moves the job to 'processing' so other workers skip it (and use SKIP LOCKED
    so a concurrent claimer never blocks on this row).
    """
    job = db.execute(
        select(ImportJob)
        .where(ImportJob.status == "pending", ImportJob.available_at <= func.now())
        .order_by(ImportJob.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()
    if job is None:
        return None

    job.status = "processing"
    job.worker_id = worker_id
    job.started_at = job.started_at or datetime.now(timezone.utc)
    job.attempt_count += 1
    db.commit()
    db.refresh(job)
    return job


def process_job(db: Session, job: ImportJob, batch_size: int = 100) -> dict:
    """Process every row of a claimed job and finalize its counters/status.

    Commits per batch so progress is durable and a crash mid-job leaves
    committed rows that reclamation (Phase 6) can resume safely. Counters are
    recomputed from import_rows at the end, making re-processing idempotent.
    """
    rows = _parse_rows(job.source_content)
    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        _process_batch(db, job.owner_id, job.id, batch)
        db.commit()

    total = db.execute(
        select(func.count(ImportRow.id)).where(ImportRow.job_id == job.id)
    ).scalar_one()
    successful = db.execute(
        select(func.count(ImportRow.id)).where(
            ImportRow.job_id == job.id, ImportRow.status == ROW_SUCCESS
        )
    ).scalar_one()
    failed = db.execute(
        select(func.count(ImportRow.id)).where(
            ImportRow.job_id == job.id, ImportRow.status == ROW_FAILED
        )
    ).scalar_one()

    job.processed_rows = total
    job.successful_rows = successful
    job.failed_rows = failed
    job.status = "completed"
    job.completed_at = datetime.now(timezone.utc)
    job.lease_expires_at = None
    job.last_error = None
    db.commit()

    return {
        "job_id": job.id,
        "total_rows": total,
        "successful_rows": successful,
        "failed_rows": failed,
    }


def mark_job_failed(db: Session, job_id: int, message: str) -> None:
    """Best-effort terminal failure for a job still being processed."""
    job = db.get(ImportJob, job_id)
    if job is not None and job.status == "processing":
        job.status = "failed"
        job.last_error = message[:1000]
        job.lease_expires_at = None
        db.commit()


__all__ = [
    "claim_next_job",
    "process_job",
    "mark_job_failed",
    "ROW_SUCCESS",
    "ROW_FAILED",
    "EXTERNAL_ID_REQUIRED",
    "NAME_REQUIRED",
    "EMAIL_REQUIRED",
    "INVALID_EMAIL",
]
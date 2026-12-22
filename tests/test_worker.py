"""Background worker integration tests (Phase 5).

Uses the real PostgreSQL test database so row locking, upserts and unique
constraints are exercised exactly as in production.

The worker is driven directly through app.workers.processor (claim + process)
so these tests focus on the logic, not on process plumbing.
"""

import json
import threading
import uuid

from sqlalchemy import func, select

from app.core.security import hash_password
from app.database import SessionLocal
from app.models.customer import Customer
from app.models.import_job import ImportJob
from app.models.import_row import ImportRow
from app.models.user import User
from app.workers import processor

WORKER_A = "worker-a"
WORKER_B = "worker-b"


def _csv(data_rows: list[str]) -> str:
    return "external_id,name,email\n" + "\n".join(data_rows) + "\n"


def _create_user(email: str) -> int:
    db = SessionLocal()
    try:
        user = User(
            email=email,
            email_lower=email.lower(),
            hashed_password=hash_password("SecurePass123"),
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _create_job(owner_id: int, csv_text: str, total_rows: int) -> int:
    db = SessionLocal()
    try:
        job = ImportJob(
            owner_id=owner_id,
            original_filename="customers.csv",
            source_content=csv_text,
            content_sha256="0" * 64,
            idempotency_key=f"key-{uuid.uuid4()}",
            status="pending",
            total_rows=total_rows,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job.id
    finally:
        db.close()


def _get_job(job_id: int) -> ImportJob:
    db = SessionLocal()
    try:
        return db.get(ImportJob, job_id)
    finally:
        db.close()


def _count(model, **filters) -> int:
    db = SessionLocal()
    try:
        query = select(func.count()).select_from(model)
        for column, value in filters.items():
            query = query.where(getattr(model, column) == value)
        return db.execute(query).scalar_one()
    finally:
        db.close()


def _claim(worker_id: str):
    """Claim one job in a fresh session; return the job id or None."""
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        return job.id if job is not None else None
    finally:
        db.close()


def _process(worker_id: str, batch_size: int = 100) -> int | None:
    """Claim and fully process one job in a fresh session; return job id or None."""
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        if job is None:
            return None
        processor.process_job(db, job, batch_size=batch_size)
        return job.id
    finally:
        db.close()


def _concurrent_claims(worker_ids: list[str]) -> list[int | None]:
    barrier = threading.Barrier(len(worker_ids))
    results: list[int | None] = []

    def run(worker_id: str) -> None:
        barrier.wait()
        results.append(_claim(worker_id))

    threads = [threading.Thread(target=run, args=(w,)) for w in worker_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


# --- Claiming ---------------------------------------------------------------


def test_claim_moves_job_to_processing_and_locks_exclusive():
    owner_id = _create_user(f"claim-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(["1,Alice,alice@example.com"]), 1)

    claimed = _claim(WORKER_A)
    assert claimed == job_id

    job = _get_job(job_id)
    assert job.status == "processing"
    assert job.worker_id == WORKER_A
    assert job.attempt_count == 1
    assert job.started_at is not None

    # Another worker cannot claim the same job.
    assert _claim(WORKER_B) is None


def test_multiple_workers_claim_distinct_jobs():
    owner_id = _create_user(f"multi-{uuid.uuid4()}@example.com")
    job_1 = _create_job(owner_id, _csv(["1,A,a@example.com"]), 1)
    job_2 = _create_job(owner_id, _csv(["2,B,b@example.com"]), 1)

    results = _concurrent_claims([WORKER_A, WORKER_B])
    claimed = {r for r in results if r is not None}
    assert claimed == {job_1, job_2}
    assert len(claimed) == 2  # no job claimed twice

    jobs = {j.id: j for j in (_get_job(job_1), _get_job(job_2))}
    assert jobs[job_1].worker_id in (WORKER_A, WORKER_B)
    assert jobs[job_2].worker_id in (WORKER_A, WORKER_B)
    assert jobs[job_1].worker_id != jobs[job_2].worker_id


# --- Processing -------------------------------------------------------------


def test_worker_imports_valid_rows_and_completes():
    owner_id = _create_user(f"valid-{uuid.uuid4()}@example.com")
    job_id = _create_job(
        owner_id,
        _csv(["1,Alice,alice@example.com", "2,Bob,bob@example.com"]),
        2,
    )

    assert _process(WORKER_A) == job_id

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.total_rows == 2
    assert job.processed_rows == 2
    assert job.successful_rows == 2
    assert job.failed_rows == 0
    assert job.completed_at is not None

    assert _count(Customer, owner_id=owner_id) == 2
    assert _count(ImportRow, job_id=job_id) == 2
    success = db_count_success(job_id)
    assert success == 2


def db_count_success(job_id: int) -> int:
    db = SessionLocal()
    try:
        return (
            db.execute(
                select(func.count(ImportRow.id)).where(
                    ImportRow.job_id == job_id,
                    ImportRow.status == processor.ROW_SUCCESS,
                )
            ).scalar_one()
        )
    finally:
        db.close()


def test_worker_records_invalid_rows_with_error_codes():
    owner_id = _create_user(f"invalid-{uuid.uuid4()}@example.com")
    job_id = _create_job(
        owner_id,
        _csv(
            [
                "1,Alice,alice@example.com",   # valid
                "2,Bob,not-an-email",          # INVALID_EMAIL
                "3,,carol@example.com",        # NAME_REQUIRED
                ",Dave,dave@example.com",      # EXTERNAL_ID_REQUIRED
            ]
        ),
        4,
    )

    assert _process(WORKER_A) == job_id

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.processed_rows == 4
    assert job.successful_rows == 1
    assert job.failed_rows == 3

    assert _count(Customer, owner_id=owner_id) == 1

    errors = _import_errors(job_id)
    assert errors[2]["code"] == processor.INVALID_EMAIL
    assert errors[2]["email"] == "not-an-email"
    assert errors[3]["code"] == processor.NAME_REQUIRED
    assert errors[3]["name"] == ""
    assert errors[4]["code"] == processor.EXTERNAL_ID_REQUIRED
    assert errors[4]["external_id"] == ""


def _import_errors(job_id: int) -> dict[int, dict]:
    db = SessionLocal()
    try:
        rows = (
            db.execute(
                select(ImportRow.row_number, ImportRow.error_code, ImportRow.raw_data)
                .where(
                    ImportRow.job_id == job_id,
                    ImportRow.status == processor.ROW_FAILED,
                )
                .order_by(ImportRow.row_number)
            )
            .all()
        )
    finally:
        db.close()
    result = {}
    for row_number, code, raw_data in rows:
        result[row_number] = {"code": code, **json.loads(raw_data)}
    return result


def test_reprocessing_does_not_create_duplicates():
    owner_id = _create_user(f"reprocess-{uuid.uuid4()}@example.com")
    job_id = _create_job(
        owner_id,
        _csv(["1,Alice,alice@example.com", "2,Bob,bob@example.com"]),
        2,
    )

    assert _process(WORKER_A) == job_id
    customers_before = _count(Customer, owner_id=owner_id)
    rows_before = _count(ImportRow, job_id=job_id)

    # Re-process the same (now completed) job directly; it must be idempotent.
    db = SessionLocal()
    try:
        job = db.get(ImportJob, job_id)
        processor.process_job(db, job, batch_size=100)
    finally:
        db.close()

    assert _count(Customer, owner_id=owner_id) == customers_before == 2
    assert _count(ImportRow, job_id=job_id) == rows_before == 2

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.successful_rows == 2
    assert job.failed_rows == 0
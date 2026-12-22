"""Phase 6 reliability and crash-recovery tests (real PostgreSQL).

Covers leases, heartbeat/renewal, expired-lease reclamation, retry/backoff,
max attempts, graceful handoff, and an actual worker crash + restart where a
separate worker subprocess is SIGKILLed mid-job and a new worker finishes it
without duplicates or lost rows.
"""

import os
import subprocess
import sys
import threading
import time
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, update

from app.core.security import hash_password
from app.database import SessionLocal
from app.models.customer import Customer
from app.models.import_job import ImportJob
from app.models.import_row import ImportRow
from app.models.user import User
from app.workers import processor

REPO_ROOT = Path(__file__).resolve().parents[1]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _past() -> datetime:
    return _now() - timedelta(seconds=1)


def _csv(valid: int, invalid: int) -> str:
    lines = ["external_id,name,email"]
    for i in range(1, valid + 1):
        lines.append(f"{i},User{i},user{i}@example.com")
    for j in range(valid + 1, valid + invalid + 1):
        lines.append(f"{j},User{j},not-an-email")  # invalid email
    return "\n".join(lines) + "\n"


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


def _create_job(
    owner_id: int, csv_text: str, total_rows: int, max_attempts: int = 3
) -> int:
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
            max_attempts=max_attempts,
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


def _set_column(job_id: int, column: str, value) -> None:
    db = SessionLocal()
    try:
        db.execute(update(ImportJob).where(ImportJob.id == job_id).values(**{column: value}))
        db.commit()
    finally:
        db.close()


def _expire_lease(job_id: int) -> None:
    _set_column(job_id, "lease_expires_at", _past())


def _make_available_now(job_id: int) -> None:
    _set_column(job_id, "available_at", _now())


def _claim(worker_id: str) -> int | None:
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        return job.id if job is not None else None
    finally:
        db.close()


def _claim_and_process(worker_id: str, batch_size: int = 100) -> int | None:
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        if job is None:
            return None
        processor.process_job(db, job, batch_size=batch_size)
        return job.id
    finally:
        db.close()


def _claim_partial_then_crash(
    worker_id: str, batch_size: int, batches: int
) -> int | None:
    """Claim and process a few batches, then stop WITHOUT finalizing (crash)."""
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        if job is None:
            return None
        processor.process_job(db, job, batch_size=batch_size, max_batches=batches)
        return job.id
    finally:
        db.close()


def _handle_error(job_id: int, message: str) -> None:
    db = SessionLocal()
    try:
        processor.handle_processing_error(db, job_id, message)
    finally:
        db.close()


def _wait_until(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s; last={last}")


# --- Leases ----------------------------------------------------------------


def test_claim_sets_lease_and_increments_attempt():
    owner_id = _create_user(f"lease-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(1, 0), 1)

    assert _claim("worker-a") == job_id

    job = _get_job(job_id)
    assert job.status == "processing"
    assert job.worker_id == "worker-a"
    assert job.attempt_count == 1
    assert job.lease_expires_at is not None
    assert job.lease_expires_at > _now()


def test_renew_lease_extends_and_detects_loss():
    owner_id = _create_user(f"renew-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(1, 0), 1)

    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, "worker-a")
        assert job is not None
        original_lease = job.lease_expires_at
        assert processor.renew_lease(db, job) is True
        db.commit()
        assert db.get(ImportJob, job_id).lease_expires_at > original_lease
    finally:
        db.close()

    # Another worker takes over after reclamation; the old lease is lost.
    _expire_lease(job_id)
    assert _claim("worker-b") == job_id

    # Current owner can still renew...
    db = SessionLocal()
    try:
        current = db.get(ImportJob, job_id)
        assert processor.renew_lease(db, current) is True
        db.commit()
    finally:
        db.close()

    # ...but a stale worker identity (old lease holder) cannot renew.
    stale = types.SimpleNamespace(id=job_id, worker_id="worker-a", status="processing")
    db = SessionLocal()
    try:
        assert processor.renew_lease(db, stale) is False
    finally:
        db.close()


# --- Reclamation and retries ------------------------------------------------


def test_expired_lease_reclaimed_by_another_worker():
    owner_id = _create_user(f"reclaim-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(2, 0), 2)

    assert _claim("worker-a") == job_id
    assert _get_job(job_id).attempt_count == 1

    _expire_lease(job_id)
    assert _claim("worker-b") == job_id

    job = _get_job(job_id)
    assert job.status == "processing"
    assert job.worker_id == "worker-b"
    assert job.attempt_count == 2  # reclaimed = new attempt


def test_max_attempts_marks_job_failed():
    owner_id = _create_user(f"maxattempt-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(1, 0), 1, max_attempts=2)

    assert _claim("worker-a") == job_id  # attempt 1
    _expire_lease(job_id)
    assert _claim("worker-b") == job_id  # reclaimed attempt 2
    _expire_lease(job_id)

    # Third claim: lease expired and attempts exhausted -> failed, not claimed.
    assert _claim("worker-c") is None
    job = _get_job(job_id)
    assert job.status == "failed"
    assert job.attempt_count == 2


def test_processing_error_retries_with_backoff_then_fails():
    owner_id = _create_user(f"retry-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(1, 0), 1, max_attempts=2)

    assert _claim("worker-a") == job_id  # attempt 1
    _handle_error(job_id, "boom")  # attempt 1 < 2 -> retry with backoff

    job = _get_job(job_id)
    assert job.status == "pending"
    assert job.lease_expires_at is None
    assert job.worker_id is None
    assert job.last_error == "boom"
    # Exponential backoff: attempt 1 -> base * 2^0 = 2s in the future.
    assert job.available_at > _now()

    # Make it claimable and retry as attempt 2; second error exhausts -> failed.
    _make_available_now(job_id)
    assert _claim("worker-b") == job_id
    assert _get_job(job_id).attempt_count == 2
    _handle_error(job_id, "boom again")

    job = _get_job(job_id)
    assert job.status == "failed"
    assert job.attempt_count == 2


# --- Crash recovery ---------------------------------------------------------


def test_crash_recovery_resumes_without_duplicates():
    """Worker A commits one batch, stops abruptly (lease left live). Worker B
    reclaims the expired lease and finishes: no duplicate customers/rows and
    no lost progress."""
    owner_id = _create_user(f"crash-{uuid.uuid4()}@example.com")
    valid, invalid = 15, 5
    job_id = _create_job(
        owner_id, _csv(valid, invalid), valid + invalid, max_attempts=3
    )
    batch_size = 5

    # Worker A claims and processes exactly one batch, then "crashes"
    # (max_batches leaves the job processing with its live lease).
    assert _claim_partial_then_crash("worker-a", batch_size, batches=1) == job_id

    job = _get_job(job_id)
    assert job.status == "processing"
    assert job.attempt_count == 1
    # At least one batch of rows is durably committed before the "crash".
    assert _count(ImportRow, job_id=job_id) == batch_size
    pre_crash_customers = _count(Customer, owner_id=owner_id)
    assert pre_crash_customers == batch_size

    # Simulate the lease elapsing (worker died / was killed).
    _expire_lease(job_id)

    # Worker B reclaims and completes the job.
    assert _claim_and_process("worker-b", batch_size=batch_size) == job_id

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.attempt_count == 2  # reclaimed and resumed
    assert job.processed_rows == valid + invalid
    assert job.successful_rows == valid
    assert job.failed_rows == invalid

    # No duplicates and no lost rows across the crash/resume boundary.
    assert _count(ImportRow, job_id=job_id) == valid + invalid
    assert _count(Customer, owner_id=owner_id) == valid
    # A row committed before the crash is still correct (not lost/duplicated).
    assert (
        _count(ImportRow, job_id=job_id, row_number=1, status=processor.ROW_SUCCESS)
        == 1
    )


def test_crash_recovery_with_real_worker_restart():
    """Genuine test: a real worker subprocess is SIGKILLed mid-job, its lease
    expires, and a second real worker subprocess finishes the job."""
    owner_id = _create_user(f"sigkill-{uuid.uuid4()}@example.com")
    valid, invalid = 200, 100
    total = valid + invalid
    job_id = _create_job(owner_id, _csv(valid, invalid), total, max_attempts=5)

    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": os.environ["DATABASE_URL"],
            "SECRET_KEY": os.environ["SECRET_KEY"],
            "APP_ENV": "test",
            "WORKER_BATCH_SIZE": "5",
            "WORKER_LEASE_SECONDS": "2",
        }
    )
    log_path = Path("/tmp") / f"worker-{uuid.uuid4()}.log"
    log_file = open(log_path, "w")

    procs: list[subprocess.Popen] = []

    def start_worker(worker_id: str) -> subprocess.Popen:
        env["WORKER_ID"] = worker_id
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.workers.run"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        procs.append(proc)
        return proc

    try:
        worker_a = start_worker("worker-a-crash")
        # Wait until worker A committed at least one batch but not finished.
        _wait_until(
            lambda: (
                (lambda j, r: j.status == "processing" and 0 < r < total)(
                    _get_job(job_id), _count(ImportRow, job_id=job_id)
                )
            ),
            timeout=20,
        )
        # Unexpectedly kill the worker (simulated crash / power loss).
        worker_a.kill()
        worker_a.wait(timeout=10)

        job = _get_job(job_id)
        assert job.status == "processing"
        assert 0 < _count(ImportRow, job_id=job_id) < total
        assert job.lease_expires_at is not None

        # Let the real lease expire, then start a fresh worker.
        _wait_until(
            lambda: (
                (lambda j: j.lease_expires_at is not None and j.lease_expires_at < _now())(
                    _get_job(job_id)
                )
            ),
            timeout=15,
        )

        worker_b = start_worker("worker-b-recovery")
        _wait_until(lambda: _get_job(job_id).status == "completed", timeout=40)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.attempt_count >= 2  # reclaimed after the crash
    assert job.processed_rows == total
    assert job.successful_rows == valid
    assert job.failed_rows == invalid
    # No duplicate customers or row results from the crash/resume.
    assert _count(Customer, owner_id=owner_id) == valid
    assert _count(ImportRow, job_id=job_id) == total
    # Spot-check a row committed before the crash survived intact.
    assert (
        _count(ImportRow, job_id=job_id, row_number=1, status=processor.ROW_SUCCESS)
        == 1
    )


# --- Graceful shutdown ------------------------------------------------------


def test_graceful_stop_hands_job_back():
    owner_id = _create_user(f"graceful-{uuid.uuid4()}@example.com")
    job_id = _create_job(owner_id, _csv(3, 0), 3)

    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, "worker-a")
        assert job is not None
        stop = threading.Event()
        stop.set()  # already stopping
        summary = processor.process_job(db, job, batch_size=2, stop_event=stop)
        assert summary.get("stopped") is True
    finally:
        db.close()

    job = _get_job(job_id)
    # Handed back to the queue (not stuck processing, not completed).
    assert job.status == "pending"
    assert job.lease_expires_at is None
    assert job.worker_id is None

    # Another worker picks it up and finishes cleanly, no duplicates.
    assert _claim_and_process("worker-b", batch_size=2) == job_id
    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.successful_rows == 3
    assert _count(Customer, owner_id=owner_id) == 3
    assert _count(ImportRow, job_id=job_id) == 3


def _claim_only(job_id: int, worker_id: str):
    """Claim a job (sets processing + lease) but process zero batches; used to
    simulate a worker that claims then dies before committing any rows."""
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        assert job is not None and job.id == job_id
    finally:
        db.close()


def test_crash_before_processing_resumes_cleanly():
    """Worker claims a job and dies before processing a single batch (lease
    left live). Another worker reclaims the expired lease and completes the job
    with correct counts and zero duplicates / zero lost rows."""
    owner_id = _create_user(f"precrash-{uuid.uuid4()}@example.com")
    valid, invalid = 10, 5
    total = valid + invalid
    job_id = _create_job(
        owner_id, _csv(valid, invalid), total, max_attempts=3
    )
    batch_size = 5

    # Worker A claims only (no batches processed), then "crashes".
    _claim_only(job_id, "worker-a")
    job = _get_job(job_id)
    assert job.status == "processing"
    assert job.attempt_count == 1
    assert job.lease_expires_at is not None
    # Zero rows committed before the crash.
    assert _count(ImportRow, job_id=job_id) == 0
    assert _count(Customer, owner_id=owner_id) == 0

    # Lease expires (worker died).
    _expire_lease(job_id)

    # Worker B reclaims and completes.
    assert _claim_and_process("worker-b", batch_size=batch_size) == job_id

    job = _get_job(job_id)
    assert job.status == "completed"
    assert job.attempt_count == 2  # reclaimed
    assert job.processed_rows == total
    assert job.successful_rows == valid
    assert job.failed_rows == invalid
    assert _count(ImportRow, job_id=job_id) == total
    assert _count(Customer, owner_id=owner_id) == valid
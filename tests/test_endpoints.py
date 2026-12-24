"""Phase 7 endpoint tests (real PostgreSQL).

Covers job list/detail/errors/retry and customer list/detail:
  * strict ownership (no cross-user data),
  * validated pagination,
  * retry eligibility and idempotent reprocessing without duplicates,
  * 401 without credentials,
  * 404 for invalid IDs / other users' resources (no existence leak).
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.models.customer import Customer
from app.models.import_job import ImportJob
from app.models.import_row import ImportRow
from app.models.user import User
from app.workers import processor

VALID_PASSWORD = "SecurePass123"


def _csv(valid: int, invalid: int) -> str:
    lines = ["external_id,name,email"]
    for i in range(1, valid + 1):
        lines.append(f"{i},User{i},user{i}@example.com")
    for j in range(valid + 1, valid + invalid + 1):
        lines.append(f"{j},User{j},not-an-email")
    return "\n".join(lines) + "\n"


def _register_user(client: TestClient, email: str) -> tuple[str, int]:
    """Register + login; return (access_token, user_id)."""
    client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": VALID_PASSWORD},
    )
    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": VALID_PASSWORD},
    )
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email_lower == email.lower()).one()
        user_id = user.id
    finally:
        db.close()
    return token, user_id


def _auth(token: str):
    return {"Authorization": f"Bearer {token}"}


def _create_job(
    owner_id: int,
    csv_text: str,
    total_rows: int,
    status: str = "pending",
    attempt_count: int = 0,
    max_attempts: int = 3,
    last_error: str | None = None,
) -> int:
    db = SessionLocal()
    try:
        job = ImportJob(
            owner_id=owner_id,
            original_filename="customers.csv",
            source_content=csv_text,
            content_sha256="0" * 64,
            idempotency_key=f"key-{uuid.uuid4()}",
            status=status,
            total_rows=total_rows,
            attempt_count=attempt_count,
            max_attempts=max_attempts,
            last_error=last_error,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job.id
    finally:
        db.close()


def _claim_and_process_one(worker_id: str = "worker-test") -> int | None:
    """Claim the oldest pending job and process it to completion/failure."""
    db = SessionLocal()
    try:
        job = processor.claim_next_job(db, worker_id)
        if job is None:
            return None
        processor.process_job(db, job, batch_size=100)
        return job.id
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


def _partial_then_fail(job_id: int, batch_size: int, batches: int, max_attempts: int):
    """Process a few batches, then mark the job exhausted-failed (simulates a
    job that used up all retry attempts after partial work)."""
    db = SessionLocal()
    try:
        job = db.get(ImportJob, job_id)
        job.status = "processing"
        job.worker_id = "setup"
        job.lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=30)
        job.attempt_count = 1
        db.commit()
        processor.process_job(db, job, batch_size=batch_size, max_batches=batches)
        job.status = "failed"
        job.attempt_count = max_attempts
        job.lease_expires_at = None
        job.worker_id = None
        job.last_error = "simulated exhaustion after partial processing"
        db.commit()
    finally:
        db.close()


def test_list_imports_paginated_and_own_only(client):
    email_a = f"list-a-{uuid.uuid4()}@example.com"
    email_b = f"list-b-{uuid.uuid4()}@example.com"
    token_a, owner_a = _register_user(client, email_a)
    token_b, owner_b = _register_user(client, email_b)

    # Insert jobs directly (list only reads; they need not be processed yet).
    for _ in range(3):
        _create_job(owner_a, _csv(1, 0), 1)
    _create_job(owner_b, _csv(1, 0), 1)

    res = client.get("/api/v1/imports", headers=_auth(token_a), params={"limit": 2, "offset": 0})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["limit"] == 2 and body["offset"] == 0
    assert all(job["owner_id"] == owner_a for job in body["items"])

    res = client.get("/api/v1/imports", headers=_auth(token_a), params={"limit": 2, "offset": 2})
    body = res.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["owner_id"] == owner_a

    # B cannot see A's jobs.
    res = client.get("/api/v1/imports", headers=_auth(token_b))
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["owner_id"] == owner_b

    # Validation errors.
    assert client.get("/api/v1/imports", headers=_auth(token_a), params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/imports", headers=_auth(token_a), params={"limit": 101}).status_code == 422
    assert client.get("/api/v1/imports", headers=_auth(token_a), params={"offset": -1}).status_code == 422


def test_get_import_detail_own_and_isolation(client):
    email_a = f"detail-a-{uuid.uuid4()}@example.com"
    email_b = f"detail-b-{uuid.uuid4()}@example.com"
    token_a, owner_a = _register_user(client, email_a)
    token_b, owner_b = _register_user(client, email_b)

    job_a = _create_job(owner_a, _csv(1, 0), 1)
    job_b = _create_job(owner_b, _csv(1, 0), 1)
    _claim_and_process_one()  # completes job_a

    res = client.get(f"/api/v1/imports/{job_a}", headers=_auth(token_a))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"] == job_a
    assert body["status"] == "completed"
    assert body["successful_rows"] == 1
    # No sensitive/internal fields leak through.
    assert "source_content" not in body
    assert "worker_id" not in body
    assert "hashed_password" not in body

    # Other user's job -> 404 (no existence leak).
    res = client.get(f"/api/v1/imports/{job_b}", headers=_auth(token_a))
    assert res.status_code == 404
    assert client.get("/api/v1/imports/999999", headers=_auth(token_a)).status_code == 404


def test_get_import_errors(client):
    email = f"errors-{uuid.uuid4()}@example.com"
    token, owner_id = _register_user(client, email)

    valid, invalid = 2, 3
    job_id = _create_job(owner_id, _csv(valid, invalid), valid + invalid)
    _claim_and_process_one()  # completes the job

    res = client.get(f"/api/v1/imports/{job_id}/errors", headers=_auth(token))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["job_id"] == job_id
    assert body["total_errors"] == invalid == 3
    assert len(body["items"]) == invalid
    assert all(item["error_code"] for item in body["items"])
    assert all(item["row_number"] for item in body["items"])
    # Invalid emails all use INVALID_EMAIL.
    assert {item["error_code"] for item in body["items"]} == {"INVALID_EMAIL"}

    # Job with no errors -> empty.
    clean_job = _create_job(owner_id, _csv(1, 0), 1)
    _claim_and_process_one()
    res = client.get(f"/api/v1/imports/{clean_job}/errors", headers=_auth(token))
    assert res.status_code == 200
    assert res.json()["total_errors"] == 0
    assert res.json()["items"] == []

    # Other user's errors -> 404: job_b belongs to token_b, accessed via token_a.
    token_b, owner_b = _register_user(client, f"err-b-{uuid.uuid4()}@example.com")
    job_b = _create_job(owner_b, _csv(1, 0), 1)
    assert client.get(f"/api/v1/imports/{job_b}/errors", headers=_auth(token)).status_code == 404


def test_retry_failed_job_resets_and_reprocesses_without_duplicates(client):
    email = f"retry-{uuid.uuid4()}@example.com"
    token, owner_id = _register_user(client, email)

    valid, invalid = 4, 2
    job_id = _create_job(owner_id, _csv(valid, invalid), valid + invalid, max_attempts=3)
    # Partially process (1 batch) then mark exhausted-failed.
    _partial_then_fail(job_id, batch_size=2, batches=1, max_attempts=3)
    before_failed = _count(ImportJob, id=job_id, status="failed")
    assert before_failed == 1
    partial_customers = _count(Customer, owner_id=owner_id)

    # Retry: resets attempt count and requeues.
    res = client.post(f"/api/v1/imports/{job_id}/retry", headers=_auth(token))
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "pending"
    assert body["attempt_count"] == 0
    assert body["lease_expires_at"] is None
    # worker_id is internal and not exposed in the response schema.

    # Reprocess fully: completes without duplicates or lost rows.
    _claim_and_process_one()
    assert _count(ImportJob, id=job_id, status="completed") == 1

    assert _count(Customer, owner_id=owner_id) == valid
    assert _count(ImportRow, job_id=job_id) == valid + invalid
    assert _count(ImportRow, job_id=job_id, status="success") == valid
    assert _count(ImportRow, job_id=job_id, status="failed") == invalid
    assert _count(ImportRow, job_id=job_id, row_number=1, status="success") == 1

    # Partial rows committed before the crash survived intact (not duplicated).
    assert _count(Customer, owner_id=owner_id) >= partial_customers


def test_retry_eligibility_and_errors(client):
    email = f"retry-elig-{uuid.uuid4()}@example.com"
    token, owner_id = _register_user(client, email)

    # completed job -> 409
    done = _create_job(owner_id, _csv(1, 0), 1)
    _claim_and_process_one()
    assert client.post(f"/api/v1/imports/{done}/retry", headers=_auth(token)).status_code == 409

    # pending job -> 409
    pending = _create_job(owner_id, _csv(1, 0), 1)
    assert client.post(f"/api/v1/imports/{pending}/retry", headers=_auth(token)).status_code == 409

    # nonexistent -> 404
    assert client.post("/api/v1/imports/999999/retry", headers=_auth(token)).status_code == 404

    # other user's failed job -> 404
    token_b, owner_b = _register_user(client, f"retry-b-{uuid.uuid4()}@example.com")
    job_b = _create_job(owner_b, _csv(1, 0), 1, max_attempts=2)
    db = SessionLocal()
    try:
        jb = db.get(ImportJob, job_b)
        jb.status = "failed"
        jb.attempt_count = jb.max_attempts
        jb.last_error = "simulated"
        db.commit()
    finally:
        db.close()
    assert client.post(f"/api/v1/imports/{job_b}/retry", headers=_auth(token)).status_code == 404


def test_customers_list_and_detail(client):
    email_a = f"cust-a-{uuid.uuid4()}@example.com"
    email_b = f"cust-b-{uuid.uuid4()}@example.com"
    token_a, owner_a = _register_user(client, email_a)
    token_b, owner_b = _register_user(client, email_b)

    job_a = _create_job(owner_a, _csv(3, 0), 3)
    job_b = _create_job(owner_b, _csv(1, 0), 1)
    _claim_and_process_one()  # completes job_a (3 customers)
    _claim_and_process_one()  # completes job_b (1 customer)

    res = client.get("/api/v1/customers", headers=_auth(token_a), params={"limit": 2, "offset": 0})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert all(c["owner_id"] == owner_a for c in body["items"])

    res = client.get("/api/v1/customers", headers=_auth(token_a), params={"limit": 2, "offset": 2})
    body = res.json()
    assert len(body["items"]) == 1

    # B cannot see A's customers.
    res = client.get("/api/v1/customers", headers=_auth(token_b))
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["owner_id"] == owner_b

    # Find one of A's customer ids.
    db = SessionLocal()
    try:
        cust = db.query(Customer).filter(Customer.owner_id == owner_a).first()
        cust_id = cust.id
    finally:
        db.close()
    res = client.get(f"/api/v1/customers/{cust_id}", headers=_auth(token_a))
    assert res.status_code == 200
    assert res.json()["id"] == cust_id
    assert res.json()["owner_id"] == owner_a
    assert "hashed_password" not in res.json()

    # Other user's / nonexistent customer -> 404.
    db = SessionLocal()
    try:
        cust_b = db.query(Customer).filter(Customer.owner_id == owner_b).first().id
    finally:
        db.close()
    assert client.get(f"/api/v1/customers/{cust_b}", headers=_auth(token_a)).status_code == 404
    assert client.get("/api/v1/customers/999999", headers=_auth(token_a)).status_code == 404


def test_unauthorized_returns_401(client):
    for path in ["/api/v1/imports", "/api/v1/customers"]:
        res = client.get(path)
        assert res.status_code == 401, f"{path}: {res.status_code}"

    token, owner_id = _register_user(client, f"unauth-{uuid.uuid4()}@example.com")
    job = _create_job(owner_id, _csv(1, 0), 1)
    for method, path in [
        ("get", f"/api/v1/imports/{job}"),
        ("get", f"/api/v1/imports/{job}/errors"),
        ("post", f"/api/v1/imports/{job}/retry"),
    ]:
        if method == "get":
            res = client.get(path)
        else:
            res = client.post(path)
        assert res.status_code == 401, f"{method} {path}: {res.status_code}"

    db = SessionLocal()
    try:
        cust = db.query(Customer).first()
    finally:
        db.close()
    if cust:
        res = client.get(f"/api/v1/customers/{cust.id}")
        assert res.status_code == 401


def test_regression_upload_still_202_and_processed(client):
    email = f"regress-{uuid.uuid4()}@example.com"
    token, _ = _register_user(client, email)

    res = client.post(
        "/api/v1/imports",
        headers={**_auth(token), "Idempotency-Key": "regress-key-1"},
        files={"file": ("c.csv", b"external_id,name,email\n1,Alice,alice@example.com\n", "text/csv")},
    )
    assert res.status_code == 202, res.text
    body = res.json()
    job_id = body["id"]

    # List reflects the uploaded job.
    res = client.get("/api/v1/imports", headers=_auth(token))
    body = res.json()
    assert body["total"] >= 1
    assert any(job["id"] == job_id for job in body["items"])

    # Worker processes it.
    _claim_and_process_one()
    res = client.get(f"/api/v1/imports/{job_id}", headers=_auth(token))
    assert res.json()["status"] == "completed"


# --- Phase 8 additions ----------------------------------------------------


def _set_job(job_id: int, **columns):
    db = SessionLocal()
    try:
        db.execute(update(ImportJob).where(ImportJob.id == job_id).values(**columns))
        db.commit()
    finally:
        db.close()


def test_customer_isolation_same_external_id_across_users(client):
    """Two users importing the SAME external_id get separate customers."""
    token_a, owner_a = _register_user(client, f"iso-a-{uuid.uuid4()}@example.com")
    token_b, owner_b = _register_user(client, f"iso-b-{uuid.uuid4()}@example.com")

    csv_text = _csv(1, 0)  # external_id "1" for both
    job_a = _create_job(owner_a, csv_text, 1)
    job_b = _create_job(owner_b, csv_text, 1)
    _claim_and_process_one()  # completes job_a
    _claim_and_process_one()  # completes job_b

    # One customer per owner, both with external_id "1".
    assert _count(Customer, owner_id=owner_a, external_id="1") == 1
    assert _count(Customer, owner_id=owner_b, external_id="1") == 1
    assert _count(Customer, owner_id=owner_a) == 1
    assert _count(Customer, owner_id=owner_b) == 1
    assert _count(Customer) == 2  # no cross-contamination

    # A's list shows only A's customer; B's only B's.
    res = client.get("/api/v1/customers", headers=_auth(token_a))
    assert res.json()["total"] == 1
    assert res.json()["items"][0]["owner_id"] == owner_a
    res = client.get("/api/v1/customers", headers=_auth(token_b))
    assert res.json()["total"] == 1
    assert res.json()["items"][0]["owner_id"] == owner_b


def test_retry_rejected_while_processing(client):
    email = f"retry-proc-{uuid.uuid4()}@example.com"
    token, owner_id = _register_user(client, email)

    job_id = _create_job(owner_id, _csv(1, 0), 1)
    # Force the job into 'processing' (e.g. a worker is mid-job).
    _set_job(
        job_id,
        status="processing",
        worker_id="worker-x",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
    )
    res = client.post(f"/api/v1/imports/{job_id}/retry", headers=_auth(token))
    assert res.status_code == 409, res.text
    # Still processing, not requeued.
    assert _count(ImportJob, id=job_id, status="processing") == 1


def test_errors_pagination(client):
    email = f"err-pag-{uuid.uuid4()}@example.com"
    token, owner_id = _register_user(client, email)

    # 5 invalid rows + 2 valid rows.
    job_id = _create_job(owner_id, _csv(2, 5), 7)
    _claim_and_process_one()

    res = client.get(
        f"/api/v1/imports/{job_id}/errors", headers=_auth(token),
        params={"limit": 2, "offset": 0},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_errors"] == 5
    assert len(body["items"]) == 2
    assert body["limit"] == 2 and body["offset"] == 0

    res = client.get(
        f"/api/v1/imports/{job_id}/errors", headers=_auth(token),
        params={"limit": 2, "offset": 4},
    )
    body = res.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["row_number"] == 7  # last invalid row

    # Invalid pagination.
    assert client.get(
        f"/api/v1/imports/{job_id}/errors", headers=_auth(token),
        params={"limit": 0},
    ).status_code == 422


# --- Health / readiness -------------------------------------------------------


def test_health_returns_ok(client):
    """Liveness probe: returns 200 without checking the database."""
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_readiness_returns_ready_with_database(client):
    res = client.get("/health/ready")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ready"
    assert body["database"] == "connected"


def test_readiness_returns_503_when_database_unreachable(client, monkeypatch):
    """Simulates an actual PostgreSQL connection failure using OperationalError,
    the exception SQLAlchemy raises when it cannot reach the database."""
    from sqlalchemy.exc import OperationalError
    from app import main as main_module

    class FakeSession:
        def execute(self, *args, **kwargs):
            raise OperationalError("connection failed", None, None)

        def close(self):
            pass

    def _fake_session_local():
        return FakeSession()

    monkeypatch.setattr(main_module, "SessionLocal", _fake_session_local)
    res = client.get("/health/ready")
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "not_ready"
    assert body["database"] == "unreachable"


def test_readiness_close_failure_does_not_override_response(client, monkeypatch):
    """A session.close() failure must not turn a valid 200 into an unhandled 500."""
    from app import main as main_module

    class FakeSession:
        def execute(self, *args, **kwargs):
            return None

        def close(self):
            raise SQLAlchemyError("close failed")

    def _fake_session_local():
        return FakeSession()

    monkeypatch.setattr(main_module, "SessionLocal", _fake_session_local)
    res = client.get("/health/ready")
    assert res.status_code == 200
    assert res.json() == {"status": "ready", "database": "connected"}


def test_readiness_close_failure_on_unreachable_db_returns_503(client, monkeypatch):
    """Even when both execute() and close() fail, the endpoint returns 503."""
    from sqlalchemy.exc import OperationalError
    from app import main as main_module

    class FakeSession:
        def execute(self, *args, **kwargs):
            raise OperationalError("connection failed", None, None)

        def close(self):
            raise SQLAlchemyError("close failed")

    def _fake_session_local():
        return FakeSession()

    monkeypatch.setattr(main_module, "SessionLocal", _fake_session_local)
    res = client.get("/health/ready")
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "not_ready"
    assert body["database"] == "unreachable"


def test_health_stays_ok_when_readiness_fails(client, monkeypatch):
    """The liveness probe must return 200 even when the database is down."""
    from sqlalchemy.exc import OperationalError
    from app import main as main_module

    class FakeSession:
        def execute(self, *args, **kwargs):
            raise OperationalError("connection failed", None, None)

        def close(self):
            pass

    def _fake_session_local():
        return FakeSession()

    monkeypatch.setattr(main_module, "SessionLocal", _fake_session_local)
    ready_res = client.get("/health/ready")
    assert ready_res.status_code == 503

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json() == {"status": "ok"}

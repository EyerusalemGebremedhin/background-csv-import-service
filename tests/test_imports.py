"""Tests for CSV upload and idempotency (Phase 4)."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.core.config import settings
from app.database import SessionLocal
from app.main import app
from app.models.import_job import ImportJob
from app.models.user import User
from app.services import imports as imports_service
from app.services.csv import parse_csv

VALID_CSV = (
    b"external_id,name,email\n"
    b"1,Alice,alice@example.com\n"
    b"2,Bob,bob@example.com\n"
)


def _register(client, email, password="SecurePass123"):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _token(client, email, password="SecurePass123"):
    r = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _upload(client, token, content, filename="customers.csv", key="key-1"):
    return client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
        files={"file": (filename, content, "text/csv")},
    )


def _count_jobs() -> int:
    db = SessionLocal()
    try:
        return db.query(ImportJob).count()
    finally:
        db.close()


def _get_job(job_id: int) -> ImportJob:
    db = SessionLocal()
    try:
        return db.get(ImportJob, job_id)
    finally:
        db.close()


# --- Valid upload -----------------------------------------------------------

def test_upload_valid_csv(client):
    email = "valid@example.com"
    user = _register(client, email)
    token = _token(client, email)

    res = _upload(client, token, VALID_CSV, key="k-valid")
    assert res.status_code == 202
    body = res.json()
    assert body["status"] == "pending"
    assert body["reused"] is False
    assert body["total_rows"] == 2
    assert len(body["content_sha256"]) == 64
    assert body["owner_id"] == user["id"]

    job = _get_job(body["id"])
    assert job.status == "pending"
    assert job.processed_rows == 0  # not processed by the upload request
    assert job.successful_rows == 0
    assert job.failed_rows == 0
    assert job.source_content == VALID_CSV.decode("utf-8")
    assert job.content_sha256 == parse_csv(VALID_CSV).sha256
    assert job.total_rows == 2


# --- Structural errors reject the upload -------------------------------------

def test_upload_missing_required_columns(client):
    email = "cols@example.com"
    _register(client, email)
    token = _token(client, email)

    res = _upload(client, token, b"external_id,name\n1,Alice\n", key="k-cols1")
    assert res.status_code == 422
    res = _upload(client, token, b"name,email\nAlice,a@example.com\n", key="k-cols2")
    assert res.status_code == 422


def test_upload_empty_csv(client):
    email = "empty@example.com"
    _register(client, email)
    token = _token(client, email)

    assert _upload(client, token, b"", key="k-e1").status_code == 422
    assert _upload(client, token, b"   \n\n", key="k-e2").status_code == 422
    # Header only, no data rows.
    assert _upload(client, token, b"external_id,name,email\n", key="k-e3").status_code == 422


def test_upload_malformed_ragged_row(client):
    email = "bad@example.com"
    _register(client, email)
    token = _token(client, email)

    content = (
        b"external_id,name,email\n"
        b"1,Alice,alice@example.com,extra\n"
        b"2,Bob,bob@example.com\n"
    )
    assert _upload(client, token, content, key="k-bad").status_code == 422


def test_upload_defers_row_level_validation(client):
    email = "rowlvl@example.com"
    _register(client, email)
    token = _token(client, email)

    # Structurally valid (correct field counts) but an invalid email value:
    # structural errors reject the upload; row-level errors are deferred to
    # the worker (Phase 5) and must NOT reject the upload here.
    content = b"external_id,name,email\n1,Alice,alice@example.com\n2,Bob,not-an-email\n"
    res = _upload(client, token, content, key="k-rowlvl")
    assert res.status_code == 202
    assert res.json()["total_rows"] == 2


# --- Oversized upload ---------------------------------------------------------

def test_upload_oversized(client, monkeypatch):
    email = "big@example.com"
    _register(client, email)
    token = _token(client, email)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    big = b"x" * (2 * 1024 * 1024)
    assert _upload(client, token, big, key="k-big").status_code == 413


# --- Authentication -----------------------------------------------------------

def test_upload_missing_auth(client):
    res = client.post(
        "/api/v1/imports",
        headers={"Idempotency-Key": "k-noauth"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert res.status_code == 401


def test_upload_invalid_token(client):
    res = client.post(
        "/api/v1/imports",
        headers={"Authorization": "Bearer garbage", "Idempotency-Key": "k-badtok"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert res.status_code == 401


def test_upload_missing_idempotency_key(client):
    email = "nokey@example.com"
    _register(client, email)
    token = _token(client, email)
    res = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert res.status_code == 202
    body = res.json()
    assert body["idempotency_key"].startswith("sha256:")


# --- Idempotency ---------------------------------------------------------------

def test_user_isolation_idempotency_key_scoped_to_owner(client):
    a = _register(client, "a@example.com")
    b = _register(client, "b@example.com")
    ta = _token(client, "a@example.com")
    tb = _token(client, "b@example.com")

    ra = _upload(client, ta, VALID_CSV, key="shared-key")
    rb = _upload(client, tb, VALID_CSV, key="shared-key")  # same key, different owner
    assert ra.status_code == 202
    assert rb.status_code == 202
    assert ra.json()["id"] != rb.json()["id"]
    assert ra.json()["owner_id"] == a["id"]
    assert rb.json()["owner_id"] == b["id"]
    assert _count_jobs() == 2


def test_repeated_same_key_same_file_replays(client):
    email = "repeat@example.com"
    _register(client, email)
    token = _token(client, email)

    r1 = _upload(client, token, VALID_CSV, key="k-repeat")
    assert r1.status_code == 202 and r1.json()["reused"] is False
    r2 = _upload(client, token, VALID_CSV, key="k-repeat")
    assert r2.status_code == 202
    assert r2.json()["reused"] is True
    assert r2.json()["id"] == r1.json()["id"]
    assert _count_jobs() == 1


def test_same_key_different_file_conflict(client):
    email = "conflict@example.com"
    _register(client, email)
    token = _token(client, email)

    assert _upload(client, token, VALID_CSV, key="k-diff").status_code == 202
    other = VALID_CSV + b"3,Carol,carol@example.com\n"
    assert _upload(client, token, other, key="k-diff").status_code == 409


# --- Idempotency without the header (content-derived key) ----------------------


def test_same_file_without_header_returns_same_job(client):
    email = "nohdr-repeat@example.com"
    _register(client, email)
    token = _token(client, email)

    r1 = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert r1.status_code == 202
    assert r1.json()["reused"] is False
    assert r1.json()["idempotency_key"].startswith("sha256:")

    r2 = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert r2.status_code == 202
    assert r2.json()["reused"] is True
    assert r2.json()["id"] == r1.json()["id"]
    assert _count_jobs() == 1


def test_different_files_without_header_create_different_jobs(client):
    email = "nohdr-diff@example.com"
    _register(client, email)
    token = _token(client, email)

    r1 = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert r1.status_code == 202
    other = VALID_CSV + b"3,Carol,carol@example.com\n"
    r2 = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("c.csv", other, "text/csv")},
    )
    assert r2.status_code == 202
    assert r2.json()["id"] != r1.json()["id"]
    assert _count_jobs() == 2


def test_header_still_works_without_conflict(client):
    email = "hdr-ok@example.com"
    _register(client, email)
    token = _token(client, email)

    r1 = _upload(client, token, VALID_CSV, key="k-hdr")
    assert r1.status_code == 202 and r1.json()["reused"] is False
    assert r1.json()["idempotency_key"] == "k-hdr"
    r2 = _upload(client, token, VALID_CSV, key="k-hdr")
    assert r2.status_code == 202 and r2.json()["reused"] is True
    assert r2.json()["id"] == r1.json()["id"]
    assert _count_jobs() == 1


# --- Idempotency edge cases ---------------------------------------------------


def test_upload_empty_idempotency_key(client):
    email = "emptykey@example.com"
    _register(client, email)
    token = _token(client, email)
    res = client.post(
        "/api/v1/imports",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": ""},
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert res.status_code == 422


def test_upload_oversized_idempotency_key(client):
    email = "bigkey@example.com"
    _register(client, email)
    token = _token(client, email)
    res = client.post(
        "/api/v1/imports",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "k" * 256,
        },
        files={"file": ("c.csv", VALID_CSV, "text/csv")},
    )
    assert res.status_code == 422


def test_concurrent_same_key_different_file(client, monkeypatch):
    email = "conc-conflict@example.com"
    _register(client, email)
    token = _token(client, email)
    other = VALID_CSV + b"3,Carol,carol@example.com\n"

    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    barrier = threading.Barrier(2, timeout=5)
    precheck_times: list[float] = []
    commit_times: list[float] = []
    lock = threading.Lock()

    original = imports_service.create_import_job

    def patched(
        db,
        user,
        *,
        filename,
        content_text,
        content_sha256,
        idempotency_key,
        total_rows,
    ):
        existing = imports_service._find_job(db, user.id, idempotency_key)
        if existing is not None:
            if existing.content_sha256 == content_sha256:
                return existing, True
            raise imports_service.IdempotencyConflictError

        job = ImportJob(
            owner_id=user.id,
            original_filename=filename,
            source_content=content_text,
            content_sha256=content_sha256,
            idempotency_key=idempotency_key,
            status="pending",
            total_rows=total_rows,
        )
        db.add(job)

        with lock:
            precheck_times.append(time.monotonic())

        # Both threads stage here before either commits: this forces genuine
        # overlap at the unique-constraint insert point.
        barrier.wait()

        with lock:
            commit_times.append(time.monotonic())

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = imports_service._find_job(db, user.id, idempotency_key)
            if existing is None:
                raise imports_service.IdempotencyConflictError
            if existing.content_sha256 == content_sha256:
                return existing, True
            raise imports_service.IdempotencyConflictError
        db.refresh(job)
        return job, False

    monkeypatch.setattr(imports_service, "create_import_job", patched)

    results: dict[str, object] = {}
    errors: dict[str, BaseException] = {}

    def fire(name: str, content: bytes):
        try:
            with TestClient(app) as c:
                results[name] = c.post(
                    "/api/v1/imports",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Idempotency-Key": "k-conc-conflict",
                    },
                    files={"file": ("c.csv", content, "text/csv")},
                )
        except BaseException as exc:  # capture worker errors explicitly
            errors[name] = exc

    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_a = ex.submit(fire, "a", VALID_CSV)
        fut_b = ex.submit(fire, "b", other)
        fut_a.result()
        fut_b.result()

    assert not errors, f"worker raised: {errors}"
    ra, rb = results["a"], results["b"]
    statuses = {ra.status_code, rb.status_code}
    assert statuses == {202, 409}, (
        f"Expected one 202 and one 409, got {ra.status_code} and {rb.status_code}"
    )

    # Concurrency evidence: both threads passed the pre-check before either
    # committed. A sequential execution cannot satisfy this ordering.
    assert len(precheck_times) == 2, f"expected 2 pre-checks, got {len(precheck_times)}"
    assert len(commit_times) == 2, f"expected 2 commits, got {len(commit_times)}"
    assert max(precheck_times) < min(commit_times), "pre-checks did not overlap commits"

    # Exactly one job in the database despite two concurrent inserts.
    from sqlalchemy import func

    db = SessionLocal()
    try:
        count = db.scalar(
            select(func.count(ImportJob.id)).where(
                ImportJob.idempotency_key == "k-conc-conflict"
            )
        )
        assert count == 1, f"expected exactly 1 job, got {count}"
    finally:
        db.close()

def test_simultaneous_duplicates_http(client):
    email = "conc@example.com"
    _register(client, email)
    token = _token(client, email)

    c1 = TestClient(app)
    c2 = TestClient(app)
    barrier = threading.Barrier(2)
    results = {}

    def fire(name, c):
        barrier.wait()
        results[name] = _upload(c, token, VALID_CSV, key="k-conc")

    with ThreadPoolExecutor(max_workers=2) as ex:
        ex.submit(fire, "a", c1)
        ex.submit(fire, "b", c2)

    ra, rb = results["a"], results["b"]
    assert ra.status_code == 202 and rb.status_code == 202
    assert ra.json()["id"] == rb.json()["id"]
    assert _count_jobs() == 1


def test_service_recovers_from_concurrent_unique_violation(client):
    email = "race@example.com"
    user = _register(client, email)
    user_id = user["id"]
    parsed = parse_csv(VALID_CSV)
    key = "race-key"
    winner_ready = threading.Event()
    outcome = {}

    def winner():
        db = SessionLocal()
        try:
            usr = db.get(User, user_id)
            job = ImportJob(
                owner_id=user_id,
                original_filename="c.csv",
                source_content=parsed.text,
                content_sha256=parsed.sha256,
                idempotency_key=key,
                status="pending",
                total_rows=parsed.total_rows,
            )
            db.add(job)
            db.flush()  # uncommitted; holds the unique key
            winner_ready.set()
            time.sleep(1.0)  # let the loser block on the insert
            db.commit()
            outcome["winner_id"] = job.id
        finally:
            db.close()

    def loser():
        db = SessionLocal()
        try:
            usr = db.get(User, user_id)
            winner_ready.wait(timeout=5)
            job, reused = imports_service.create_import_job(
                db,
                usr,
                filename="c.csv",
                content_text=parsed.text,
                content_sha256=parsed.sha256,
                idempotency_key=key,
                total_rows=parsed.total_rows,
            )
            outcome["loser_id"] = job.id
            outcome["loser_reused"] = reused
        except Exception as exc:  # pragma: no cover
            outcome["loser_error"] = repr(exc)
        finally:
            db.close()

    t1 = threading.Thread(target=winner)
    t2 = threading.Thread(target=loser)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert "winner_id" in outcome
    assert "loser_error" not in outcome, outcome.get("loser_error")
    assert outcome["loser_id"] == outcome["winner_id"]
    assert outcome["loser_reused"] is True
    assert _count_jobs() == 1


def test_service_concurrent_creates_single_job(client):
    email = "conc-svc@example.com"
    user = _register(client, email)
    user_id = user["id"]
    parsed = parse_csv(VALID_CSV)
    key = "conc-svc-key"
    barrier = threading.Barrier(2)
    results = {}

    def call(idx):
        db = SessionLocal()
        try:
            usr = db.get(User, user_id)
            barrier.wait(timeout=5)
            job, reused = imports_service.create_import_job(
                db,
                usr,
                filename="c.csv",
                content_text=parsed.text,
                content_sha256=parsed.sha256,
                idempotency_key=key,
                total_rows=parsed.total_rows,
            )
            results[idx] = (job.id, reused)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as ex:
        ex.submit(call, 0)
        ex.submit(call, 1)

    assert len({results[0][0], results[1][0]}) == 1
    assert _count_jobs() == 1
    assert any(results[i][1] is True for i in (0, 1))


# --- Additional CSV validation (Phase 8) -------------------------------------


def test_upload_duplicate_headers(client):
    email = "dupheaders@example.com"
    _register(client, email)
    token = _token(client, email)
    # The header contains 'email' twice -> ambiguous, reject structurally.
    content = b"external_id,name,email,email\n1,Alice,alice@example.com,extra\n"
    assert _upload(client, token, content, key="k-duph").status_code == 422


def test_upload_oversized_at_default_limit(client, monkeypatch):
    email = "boundary@example.com"
    _register(client, email)
    token = _token(client, email)
    # Default limit is 5 MB; a file just over it must return 413.
    big = b"external_id,name,email\n" + b"1,Alice,alice@example.com\n" * 1000
    big = big + b"x" * (6 * 1024 * 1024)
    assert _upload(client, token, big, key="k-boundary").status_code == 413

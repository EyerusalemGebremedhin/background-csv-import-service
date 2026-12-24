"""Authentication API tests.

Covers registration, login, the current-user endpoint, and all failure
modes required for Phase 3.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from jose import jwt

from app.core.config import settings
from app.core.security import create_access_token
from app.database import SessionLocal
from app.models.user import User

VALID_EMAIL = "user@example.com"
VALID_PASSWORD = "SecurePass123"  # upper, lower, digit, >= 8 chars
OTHER_EMAIL = "other@example.com"


def _register(client, email=VALID_EMAIL, password=VALID_PASSWORD):
    return client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )


def _login(client, email=VALID_EMAIL, password=VALID_PASSWORD):
    return client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )


def _auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def _get_user_id(email: str) -> int:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email_lower == email.lower()).one()
        return user.id
    finally:
        db.close()


# --- Registration ---------------------------------------------------------

def test_register_success(client):
    res = _register(client)
    assert res.status_code == 201
    body = res.json()
    assert body["email"] == VALID_EMAIL
    assert body["is_active"] is True
    assert "id" in body and "created_at" in body
    # Never leak credentials.
    assert "password" not in body
    assert "hashed_password" not in body


def test_register_normalizes_email(client):
    res = _register(client, email="Person@Example.COM")
    assert res.status_code == 201
    assert res.json()["email"] == "person@example.com"


def test_register_duplicate_email(client):
    assert _register(client).status_code == 201
    # Different casing must still be treated as a duplicate.
    res = _register(client, email="USER@EXAMPLE.com")
    assert res.status_code == 409


def test_register_invalid_email(client):
    res = _register(client, email="not-an-email")
    assert res.status_code == 422


def test_register_weak_password(client):
    # Missing uppercase letter.
    assert _register(client, password="lowercase1").status_code == 422
    # Missing digit.
    assert _register(client, password="NoDigitsHere").status_code == 422
    # Too short.
    assert _register(client, password="Ab1").status_code == 422


# --- Login -----------------------------------------------------------------

def test_login_success(client):
    assert _register(client).status_code == 201
    res = _login(client)
    assert res.status_code == 200
    body = res.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    # The token works for /auth/me.
    me = client.get(
        "/api/v1/auth/me", headers=_auth_header(body["access_token"])
    )
    assert me.status_code == 200
    assert me.json()["email"] == VALID_EMAIL


def test_login_incorrect_password(client):
    assert _register(client).status_code == 201
    res = _login(client, password="WrongPass123")
    assert res.status_code == 401


def test_login_unknown_email(client):
    res = _login(client, email="nobody@example.com", password=VALID_PASSWORD)
    assert res.status_code == 401


# --- /auth/me --------------------------------------------------------------

def test_me_success(client):
    assert _register(client).status_code == 201
    token = _login(client).json()["access_token"]
    res = client.get("/api/v1/auth/me", headers=_auth_header(token))
    assert res.status_code == 200
    body = res.json()
    assert body["email"] == VALID_EMAIL
    assert body["is_active"] is True
    assert "hashed_password" not in body
    assert "password" not in body


def test_me_missing_token(client):
    res = client.get("/api/v1/auth/me")
    assert res.status_code == 401


def test_me_invalid_token(client):
    # Correctly signed but with a different secret -> signature invalid.
    forged = jwt.encode(
        {"sub": "1", "type": "access"},
        "wrong-secret-key",
        algorithm="HS256",
    )
    res = client.get("/api/v1/auth/me", headers=_auth_header(forged))
    assert res.status_code == 401

    # Garbage token.
    res2 = client.get(
        "/api/v1/auth/me", headers=_auth_header("not.a.jwt")
    )
    assert res2.status_code == 401


def test_me_expired_token(client):
    assert _register(client).status_code == 201
    user_id = _get_user_id(VALID_EMAIL)
    # Token that expires in the past.
    expired = create_access_token(subject=user_id, expires_minutes=-1)
    res = client.get("/api/v1/auth/me", headers=_auth_header(expired))
    assert res.status_code == 401


def test_me_inactive_user(client):
    assert _register(client).status_code == 201
    user_id = _get_user_id(VALID_EMAIL)
    # Deactivate the account directly in the database.
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        user.is_active = False
        db.commit()
    finally:
        db.close()

    # A validly signed token for the inactive user must still be rejected.
    token = create_access_token(subject=user_id)
    res = client.get("/api/v1/auth/me", headers=_auth_header(token))
    assert res.status_code == 401

    # And the inactive account cannot log in either.
    assert _login(client).status_code == 401


def test_me_nonexistent_user(client):
    # Validly signed token, but the user id does not exist.
    token = create_access_token(subject=999999)
    res = client.get("/api/v1/auth/me", headers=_auth_header(token))
    assert res.status_code == 401


def test_login_inactive_user(client):
    assert _register(client).status_code == 201
    user_id = _get_user_id(VALID_EMAIL)
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        user.is_active = False
        db.commit()
    finally:
        db.close()
    assert _login(client).status_code == 401


# --- Rate limiting -----------------------------------------------------------


def test_register_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60.0)
    for i in range(3):
        assert _register(client, email=f"user{i}@example.com").status_code == 201
    res = _register(client, email="too-many@example.com")
    assert res.status_code == 429
    assert "Retry-After" in res.headers


def test_login_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60.0)
    assert _register(client).status_code == 201
    for _ in range(3):
        assert _login(client).status_code == 200
    res = _login(client)
    assert res.status_code == 429
    assert "Retry-After" in res.headers


def test_rate_limit_recovers_after_window(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_REQUESTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 1.0)
    assert _register(client).status_code == 201
    assert _login(client).status_code == 200
    # Exhaust the limit for login.
    assert _login(client).status_code == 200
    assert _login(client).status_code == 429
    # Wait out the window; the next request should succeed again.
    time.sleep(1.1)
    assert _login(client).status_code == 200


def test_rate_limit_separate_endpoints(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_REQUESTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60.0)
    assert _register(client, email="rl1@example.com", password=VALID_PASSWORD).status_code == 201
    assert _register(client, email="rl2@example.com", password=VALID_PASSWORD).status_code == 201
    assert _register(client, email="rl3@example.com").status_code == 429
    # Login has its own counter and is not blocked by the registration limit.
    assert _login(client, email="rl1@example.com", password=VALID_PASSWORD).status_code == 200


def test_concurrent_rate_limit_enforced(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60.0)
    assert _register(client).status_code == 201

    from app.main import app
    from fastapi.testclient import TestClient

    barrier = threading.Barrier(20)
    results: dict[int, int] = {}

    def fire():
        barrier.wait()
        with TestClient(app) as c:
            res = c.post(
                "/api/v1/auth/login",
                json={"email": VALID_EMAIL, "password": VALID_PASSWORD},
            )
        results[res.status_code] = results.get(res.status_code, 0) + 1

    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(fire) for _ in range(20)]
        for future in futures:
            future.result()

    assert results.get(200, 0) == 3
    assert results.get(429, 0) == 17


def test_expired_buckets_are_removed(monkeypatch):
    import app.core.rate_limit as rl

    now = [1000.0]
    monkeypatch.setattr(rl, "_now", lambda: now[0])

    limiter = rl.SlidingWindowLimiter(max_keys=100)
    limiter.check("login", "1.2.3.4")
    limiter.check("login", "5.6.7.8")
    assert len(limiter._hits) == 2

    now[0] += 61
    limiter.prune_expired()
    assert len(limiter._hits) == 0


def test_max_keys_bounds_memory(monkeypatch):
    import app.core.rate_limit as rl

    now = [1000.0]
    monkeypatch.setattr(rl, "_now", lambda: now[0])

    limiter = rl.SlidingWindowLimiter(max_keys=3)
    for i in range(5):
        limiter.check("login", f"10.0.0.{i}")
    assert len(limiter._hits) <= 3


def test_trusted_proxy_uses_first_untrusted_forwarded_hop(monkeypatch):
    import app.core.rate_limit as rl

    monkeypatch.setattr(settings, "RATE_LIMIT_TRUSTED_PROXIES", "10.0.0.1")
    req = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-forwarded-for": "203.0.113.5, 10.0.0.1"},
    )
    assert rl._client_identifier(req) == "203.0.113.5"


def test_untrusted_proxy_ignores_forwarded_header(monkeypatch):
    import app.core.rate_limit as rl

    monkeypatch.setattr(settings, "RATE_LIMIT_TRUSTED_PROXIES", "")
    req = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-forwarded-for": "203.0.113.5"},
    )
    assert rl._client_identifier(req) == "10.0.0.1"


def test_rate_limit_config_rejects_invalid_values():
    from pydantic import ValidationError

    from app.core.config import Settings

    base = dict(
        DATABASE_URL="postgresql+psycopg2://x@127.0.0.1:5433/csv_import_service_test",
        SECRET_KEY="k",
    )
    with pytest.raises(ValidationError):
        Settings(**base, AUTH_RATE_LIMIT_MAX_REQUESTS=0)
    with pytest.raises(ValidationError):
        Settings(**base, AUTH_RATE_LIMIT_WINDOW_SECONDS=0)
    with pytest.raises(ValidationError):
        Settings(**base, AUTH_RATE_LIMIT_WINDOW_SECONDS=float("nan"))
    with pytest.raises(ValidationError):
        Settings(**base, RATE_LIMIT_MAX_KEYS=0)


def test_global_limiter_uses_rate_limit_max_keys():
    import app.core.rate_limit as rl

    assert rl.limiter._max_keys == settings.RATE_LIMIT_MAX_KEYS


__all__ = [
    "OTHER_EMAIL",
    "VALID_EMAIL",
    "VALID_PASSWORD",
    "_auth_header",
    "_login",
    "_register",
]

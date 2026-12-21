"""Password hashing and JWT token utilities.

Passwords are hashed with Argon2id (the modern, memory-hard algorithm
recommended by OWASP). Tokens are signed HS256 JWTs whose signing secret
comes only from the environment (Settings.SECRET_KEY).
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from jose import JWTError, jwt

from app.core.config import settings

# Argon2id parameters. These follow OWASP's minimum guidance (~19 MiB memory,
# 2 iterations, 1 lane) while staying fast enough for a login request.
_password_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=19456,  # 19 MiB
    parallelism=1,
)

ALGORITHM = "HS256"
TOKEN_TYPE = "access"


def hash_password(password: str) -> str:
    """Return an Argon2id hash for a plain-text password."""
    return _password_hasher.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    """Return True if password matches the Argon2 hash.

    Any malformed hash or mismatch is treated as a failed verification so a
    corrupted record cannot cause an unexpected 500 during login.
    """
    try:
        return _password_hasher.verify(hashed_password, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def create_access_token(subject: str | int, expires_minutes: int | None = None) -> str:
    """Create a signed JWT access token for the given user id."""
    expire_minutes = (
        settings.ACCESS_TOKEN_EXPIRE_MINUTES
        if expires_minutes is None
        else expires_minutes
    )
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(subject),
        "type": TOKEN_TYPE,
        "iat": now,
        "exp": now + timedelta(minutes=expire_minutes),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    """Verify and decode a JWT.

    Raises jose.JWTError (including ExpiredSignatureError) if the signature
    is invalid, the token is malformed, or it has expired.
    """
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])


__all__ = [
    "ALGORITHM",
    "TOKEN_TYPE",
    "create_access_token",
    "decode_access_token",
    "hash_password",
    "verify_password",
]

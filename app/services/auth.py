"""Authentication business logic.

Registration and login are kept separate from HTTP concerns so the rules are
explicit and testable. Emails are normalized (trimmed + lowercased) before
lookup or storage so casing cannot create duplicate accounts.
"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_password, verify_password
from app.models.user import User
from app.schemas.user import LoginRequest, UserCreate


class EmailAlreadyExistsError(Exception):
    """Raised when registration targets an already-registered email."""


class InvalidCredentialsError(Exception):
    """Raised when login credentials are missing or incorrect.

    The same error is used for unknown emails, wrong passwords, and inactive
    accounts so the response never reveals which of those happened.
    """


# Verified against when the email does not exist so login timing does not
# reveal whether an account is registered. Computed once at import.
_DUMMY_HASH = hash_password("timing-attack-placeholder-password")


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def register_user(db: Session, payload: UserCreate) -> User:
    """Create a user from a validated registration payload.

    Raises EmailAlreadyExistsError if the normalized email is taken (either
    found beforehand or lost in a concurrent insert).
    """
    email = _normalize_email(payload.email)

    existing = db.scalar(select(User).where(User.email_lower == email))
    if existing is not None:
        raise EmailAlreadyExistsError

    user = User(
        email=email,
        email_lower=email,
        hashed_password=hash_password(payload.password),
        is_active=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # Unique(email_lower) won a race; roll back and report the conflict.
        db.rollback()
        raise EmailAlreadyExistsError
    db.refresh(user)
    return user


def authenticate_user(db: Session, payload: LoginRequest) -> User:
    """Return the user for valid credentials.

    Raises InvalidCredentialsError for unknown emails, wrong passwords, and
    inactive accounts (all indistinguishable to the caller).
    """
    email = _normalize_email(payload.email)
    user = db.scalar(select(User).where(User.email_lower == email))

    if user is None:
        # Keep timing consistent to avoid leaking account existence.
        verify_password(payload.password, _DUMMY_HASH)
        raise InvalidCredentialsError

    if not verify_password(payload.password, user.hashed_password):
        raise InvalidCredentialsError
    if not user.is_active:
        raise InvalidCredentialsError
    return user


__all__ = [
    "EmailAlreadyExistsError",
    "InvalidCredentialsError",
    "authenticate_user",
    "register_user",
]

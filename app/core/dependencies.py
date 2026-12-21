"""Reusable FastAPI dependencies.

get_db is re-exported here from app.database so there is a single session
implementation. get_current_user extracts the Bearer token, validates the
JWT, and loads the authenticated user from the database. Identity always
comes from the verified token -- never from a client-supplied owner_id.
"""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy.orm import Session

from app.core.security import decode_access_token
from app.database import get_db
from app.models.user import User

# tokenUrl points Swagger UI's Authorize dialog at the real login route.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")

DbSession = Annotated[Session, Depends(get_db)]


def _unauthorized() -> HTTPException:
    """Build the standard 401 returned for any token/identity problem."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: DbSession,
) -> User:
    """Return the user authenticated by a valid Bearer JWT.

    Raises 401 when the token is missing, malformed, has an invalid
    signature, is expired, or refers to a nonexistent/inactive user.
    """
    try:
        payload = decode_access_token(token)
    except JWTError:
        raise _unauthorized()

    if payload.get("type") != "access":
        raise _unauthorized()

    subject = payload.get("sub")
    try:
        user_id = int(subject)
    except (TypeError, ValueError):
        raise _unauthorized()

    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise _unauthorized()
    return user


# Convenience alias for protected endpoints: current_user: CurrentUser
CurrentUser = Annotated[User, Depends(get_current_user)]

__all__ = ["CurrentUser", "DbSession", "get_current_user", "get_db"]

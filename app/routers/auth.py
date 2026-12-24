"""Authentication endpoints.

Routes (mounted under /api/v1):
  POST /auth/register - create a user (201) or 409 if the email exists
  POST /auth/login    - exchange credentials for a JWT (200) or 401
  GET  /auth/me       - return the current user's safe profile (401 if invalid)
"""

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.dependencies import CurrentUser, DbSession
from app.core.rate_limit import rate_limit
from app.core.security import create_access_token
from app.schemas.user import LoginRequest, TokenResponse, UserCreate, UserResponse
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    payload: UserCreate,
    db: DbSession,
    _rate_limit: None = Depends(rate_limit("register")),
):
    """Register a new account. Password is hashed with Argon2; the hash is
    never returned."""
    try:
        user = auth_service.register_user(db, payload)
    except auth_service.EmailAlreadyExistsError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )
    return user


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    db: DbSession,
    _rate_limit: None = Depends(rate_limit("login")),
):
    """Verify credentials and return a signed JWT access token."""
    try:
        user = auth_service.authenticate_user(db, payload)
    except auth_service.InvalidCredentialsError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return TokenResponse(access_token=create_access_token(subject=user.id))


@router.get("/me", response_model=UserResponse)
def read_me(current_user: CurrentUser):
    """Return the authenticated user's safe profile."""
    return current_user


__all__ = ["router"]

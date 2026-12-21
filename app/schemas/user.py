"""Pydantic schemas for authentication.

Only safe fields are exposed in responses. hashed_password is never part of
any schema, so it cannot leak through serialization.
"""

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator


class UserCreate(BaseModel):
    """Registration payload."""

    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def _password_policy(cls, value: str) -> str:
        # Reasonable policy: at least 8 characters with upper, lower, digit.
        if not any(c.isupper() for c in value):
            raise ValueError("Password must contain an uppercase letter")
        if not any(c.islower() for c in value):
            raise ValueError("Password must contain a lowercase letter")
        if not any(c.isdigit() for c in value):
            raise ValueError("Password must contain a digit")
        return value


class UserResponse(BaseModel):
    """Safe user representation returned by the API."""

    id: int
    email: str
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class LoginRequest(BaseModel):
    """Login payload. The password policy applies at registration only."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    """JWT access token returned after a successful login."""

    access_token: str
    token_type: str = "bearer"


__all__ = ["LoginRequest", "TokenResponse", "UserCreate", "UserResponse"]

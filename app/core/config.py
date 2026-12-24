"""Application configuration loaded from environment variables.

A `.env` file is loaded automatically by python-dotenv when present.
Never store real credentials in version control; see `.env.example`.
"""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


def normalize_database_url(url: str) -> str:
    """Render provides postgres:// URLs; SQLAlchemy needs postgresql://."""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


class Settings(BaseSettings):
    """Application configuration.

    DATABASE_URL is required and must be set via environment variable or .env file.
    """

    DATABASE_URL: str
    APP_ENV: str = "development"
    # Required from the environment (never committed). Generate with:
    #   python -c "import secrets; print(secrets.token_urlsafe(48))"
    SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    MAX_UPLOAD_SIZE_MB: int = 5
    WORKER_POLL_INTERVAL_SECONDS: float = 1.0
    WORKER_BATCH_SIZE: int = 100
    WORKER_LEASE_SECONDS: int = 30
    WORKER_RETRY_BASE_SECONDS: int = 2
    AUTH_RATE_LIMIT_MAX_REQUESTS: int = Field(default=5, ge=1)
    AUTH_RATE_LIMIT_WINDOW_SECONDS: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    RATE_LIMIT_TRUSTED_PROXIES: str = ""
    RATE_LIMIT_MAX_KEYS: int = Field(default=10000, ge=1)

    @field_validator("DATABASE_URL")
    @classmethod
    def _normalize_database_url(cls, v: str) -> str:
        return normalize_database_url(v)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()

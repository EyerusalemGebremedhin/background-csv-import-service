"""Application configuration loaded from environment variables.

A `.env` file is loaded automatically by python-dotenv when present.
Never store real credentials in version control; see `.env.example`.
"""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application configuration.

    DATABASE_URL is required and must be set via environment variable or .env file.
    """

    DATABASE_URL: str
    APP_ENV: str = "development"
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    MAX_UPLOAD_SIZE_MB: int = 5

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()

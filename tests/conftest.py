"""Test configuration.

Environment must be set before importing the app (Settings requires
DATABASE_URL and SECRET_KEY). Each test gets a clean schema so tests are
isolated and order-independent.
"""

import os

os.environ["DATABASE_URL"] = (
    "postgresql+psycopg2://ticketadmin@127.0.0.1:5433/csv_import_service_test"
)
os.environ["SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["APP_ENV"] = "test"
os.environ["ACCESS_TOKEN_EXPIRE_MINUTES"] = "30"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.rate_limit import limiter  # noqa: E402
from app import models  # noqa: E402,F401  (register all models on metadata)
from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    """Recreate all tables and clear rate-limit state before each test."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    limiter.reset()
    yield


@pytest.fixture
def client():
    return TestClient(app)


__all__ = ["client", "clean_database"]

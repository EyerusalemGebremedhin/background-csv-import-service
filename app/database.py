"""Database configuration.

Creates the SQLAlchemy engine, session factory, and declarative base.
The get_db() dependency is defined here and re-exported by
app.core.dependencies so there is only one implementation.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from app.core.config import settings

# Synchronous engine using psycopg2. PostgreSQL transactions and row-level
# locking (SELECT ... FOR UPDATE SKIP LOCKED) are used for safe concurrent
# job claiming by multiple workers.
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """Yield a SQLAlchemy session and always close it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

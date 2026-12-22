"""Import job creation with database-safe idempotency.

The UNIQUE(owner_id, idempotency_key) constraint is the source of truth for
idempotency. The pre-check below is only a fast path; correctness under
concurrency comes from the constraint plus transaction recovery on
IntegrityError (rollback, re-read, then replay or conflict).
"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.import_job import ImportJob
from app.models.user import User


class IdempotencyConflictError(Exception):
    """The idempotency key was already used with a different file."""


def _find_job(db: Session, owner_id: int, idempotency_key: str) -> ImportJob | None:
    return db.scalar(
        select(ImportJob).where(
            ImportJob.owner_id == owner_id,
            ImportJob.idempotency_key == idempotency_key,
        )
    )


def create_import_job(
    db: Session,
    user: User,
    *,
    filename: str,
    content_text: str,
    content_sha256: str,
    idempotency_key: str,
    total_rows: int,
) -> tuple[ImportJob, bool]:
    existing = _find_job(db, user.id, idempotency_key)
    if existing is not None:
        if existing.content_sha256 == content_sha256:
            return existing, True
        raise IdempotencyConflictError

    job = ImportJob(
        owner_id=user.id,
        original_filename=filename,
        source_content=content_text,
        content_sha256=content_sha256,
        idempotency_key=idempotency_key,
        status="pending",
        total_rows=total_rows,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _find_job(db, user.id, idempotency_key)
        if existing is None:
            raise IdempotencyConflictError
        if existing.content_sha256 == content_sha256:
            return existing, True
        raise IdempotencyConflictError
    db.refresh(job)
    return job, False

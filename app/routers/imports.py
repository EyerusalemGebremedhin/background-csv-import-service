"""Import job endpoints: upload (Phase 4), list/detail/errors (Phase 7), retry.

Ownership always comes from the authenticated token, never a client-supplied
owner_id. Missing or other-owned jobs return 404 (no existence leak).
"""

from datetime import datetime, timezone

from fastapi import APIRouter, File, Header, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select

from app.core.config import settings
from app.core.dependencies import CurrentUser, DbSession
from app.models.import_job import ImportJob
from app.models.import_row import ImportRow
from app.schemas.import_job import (
    ImportJobDetail,
    ImportJobPage,
    ImportRowError,
    ImportRowErrors,
    ImportUploadResponse,
)
from app.services import imports as imports_service
from app.services.csv import CsvValidationError, parse_csv
from app.workers.processor import ROW_FAILED

router = APIRouter(prefix="/imports", tags=["imports"])

CHUNK_SIZE = 64 * 1024
MAX_PAGE_SIZE = 100


def _read_upload(file: UploadFile, max_bytes: int) -> bytes:
    stream = file.file
    stream.seek(0)
    chunks = []
    total = 0
    while True:
        chunk = stream.read(CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="File exceeds the maximum allowed size of 5 MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _job_detail(job: ImportJob) -> ImportJobDetail:
    return ImportJobDetail(
        id=job.id,
        owner_id=job.owner_id,
        status=job.status,
        original_filename=job.original_filename,
        content_sha256=job.content_sha256,
        idempotency_key=job.idempotency_key,
        total_rows=job.total_rows,
        processed_rows=job.processed_rows,
        successful_rows=job.successful_rows,
        failed_rows=job.failed_rows,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        last_error=job.last_error,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        available_at=job.available_at,
        lease_expires_at=job.lease_expires_at,
    )


def _owned_job_or_404(db, job_id: int, user_id: int) -> ImportJob:
    job = db.scalar(
        select(ImportJob).where(
            ImportJob.id == job_id, ImportJob.owner_id == user_id
        )
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Import job not found",
        )
    return job


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ImportUploadResponse,
)
def create_import(
    current_user: CurrentUser,
    db: DbSession,
    file: UploadFile = File(...),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="File name is required",
        )

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    content = _read_upload(file, max_bytes)

    try:
        parsed = parse_csv(content)
    except CsvValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        )

    if idempotency_key is None:
        # No header supplied: derive an idempotency key from the file content so
        # a retry with the same file returns the same job (no random UUID).
        key = "sha256:" + parsed.sha256
    else:
        key = idempotency_key.strip()
        if not key:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Idempotency-Key header is required",
            )
        if len(key) > 255:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Idempotency-Key must be at most 255 characters",
            )

    try:
        job, reused = imports_service.create_import_job(
            db,
            current_user,
            filename=file.filename,
            content_text=parsed.text,
            content_sha256=parsed.sha256,
            idempotency_key=key,
            total_rows=parsed.total_rows,
        )
    except imports_service.IdempotencyConflictError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key already used with a different file",
        )

    return ImportUploadResponse(
        id=job.id,
        owner_id=job.owner_id,
        status=job.status,
        original_filename=job.original_filename,
        content_sha256=job.content_sha256,
        idempotency_key=job.idempotency_key,
        total_rows=job.total_rows,
        created_at=job.created_at,
        reused=reused,
    )


@router.get("", response_model=ImportJobPage)
def list_imports(
    current_user: CurrentUser,
    db: DbSession,
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
):
    """List the authenticated user's import jobs, newest first, paginated."""
    owner_filter = ImportJob.owner_id == current_user.id
    total = db.scalar(select(func.count()).select_from(ImportJob).where(owner_filter)) or 0
    items = db.scalars(
        select(ImportJob)
        .where(owner_filter)
        .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return ImportJobPage(
        items=[_job_detail(job) for job in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{job_id}", response_model=ImportJobDetail)
def get_import(job_id: int, current_user: CurrentUser, db: DbSession):
    """Retrieve one job's status and progress. 404 if missing or not owned."""
    return _job_detail(_owned_job_or_404(db, job_id, current_user.id))


@router.get("/{job_id}/errors", response_model=ImportRowErrors)
def get_import_errors(
    job_id: int,
    current_user: CurrentUser,
    db: DbSession,
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
):
    """Retrieve row-level validation errors for one of the user's jobs."""
    job = _owned_job_or_404(db, job_id, current_user.id)
    base = select(ImportRow).where(
        ImportRow.job_id == job_id, ImportRow.status == ROW_FAILED
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.scalars(base.order_by(ImportRow.row_number).limit(limit).offset(offset)).all()
    items = [
        ImportRowError(
            row_number=row.row_number,
            external_id=row.external_id,
            status=row.status,
            error_code=row.error_code,
            error_message=row.error_message,
            raw_data=row.raw_data,
        )
        for row in rows
    ]
    return ImportRowErrors(
        job_id=job.id,
        total_errors=total,
        limit=limit,
        offset=offset,
        items=items,
    )


@router.post(
    "/{job_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ImportJobDetail,
)
def retry_import(job_id: int, current_user: CurrentUser, db: DbSession):
    """Requeue a failed job for processing.

    Only jobs in the terminal 'failed' state are eligible. This is an explicit
    operator action that starts a fresh attempt cycle (attempt_count resets to
    0); the worker still enforces max_attempts automatically within that cycle
    and cannot loop forever on its own. Re-processing is idempotent, so retry
    never duplicates customers or rows.
    """
    job = _owned_job_or_404(db, job_id, current_user.id)
    if job.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Only failed jobs can be retried; "
                f"this job is '{job.status}'"
            ),
        )

    job.status = "pending"
    job.available_at = datetime.now(timezone.utc)
    job.lease_expires_at = None
    job.worker_id = None
    job.attempt_count = 0
    job.last_error = None
    job.completed_at = None
    db.commit()
    db.refresh(job)
    return _job_detail(job)


__all__ = ["router"]
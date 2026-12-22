"""CSV upload endpoint (Phase 4).

Validates the CSV structure, stores the raw file on a new pending job, and
returns 202 immediately. No customer processing happens here; the background
worker (a later phase) will process the job. Idempotency is enforced by the
database unique constraint, not by a lookup alone, and ownership comes from
the authenticated user.
"""

from fastapi import APIRouter, File, Header, HTTPException, UploadFile, status

from app.core.config import settings
from app.core.dependencies import CurrentUser, DbSession
from app.schemas.import_job import ImportUploadResponse
from app.services import imports as imports_service
from app.services.csv import CsvValidationError, parse_csv

router = APIRouter(prefix="/imports", tags=["imports"])

CHUNK_SIZE = 64 * 1024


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


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ImportUploadResponse,
)
def create_import(
    current_user: CurrentUser,
    db: DbSession,
    file: UploadFile = File(...),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
):
    key = (idempotency_key or "").strip()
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


__all__ = ["router"]

"""Pydantic schemas for import jobs.

Only safe fields are exposed. source_content and worker_id (internal) are
never included, and customer/password data is never part of these schemas.
"""

from datetime import datetime

from pydantic import BaseModel

from app.schemas.common import Page


class ImportUploadResponse(BaseModel):
    id: int
    owner_id: int
    status: str
    original_filename: str
    content_sha256: str
    idempotency_key: str
    total_rows: int
    created_at: datetime
    reused: bool


class ImportJobDetail(BaseModel):
    """Full progress/status for a single job (safe, non-sensitive fields)."""

    model_config = {"from_attributes": True}

    id: int
    owner_id: int
    status: str
    original_filename: str
    content_sha256: str
    idempotency_key: str
    total_rows: int
    processed_rows: int
    successful_rows: int
    failed_rows: int
    attempt_count: int
    max_attempts: int
    last_error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    available_at: datetime | None = None
    lease_expires_at: datetime | None = None


class ImportJobPage(Page[ImportJobDetail]):
    pass


class ImportRowError(BaseModel):
    """A single failed CSV row and its actionable validation error."""

    model_config = {"from_attributes": True}

    row_number: int
    external_id: str | None = None
    status: str
    error_code: str | None = None
    error_message: str | None = None
    raw_data: str | None = None


class ImportRowErrors(BaseModel):
    job_id: int
    total_errors: int
    limit: int
    offset: int
    items: list[ImportRowError]


__all__ = [
    "ImportUploadResponse",
    "ImportJobDetail",
    "ImportJobPage",
    "ImportRowError",
    "ImportRowErrors",
]
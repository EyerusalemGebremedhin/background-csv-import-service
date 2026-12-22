"""Pydantic schemas for import jobs."""

from datetime import datetime

from pydantic import BaseModel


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


__all__ = ["ImportUploadResponse"]

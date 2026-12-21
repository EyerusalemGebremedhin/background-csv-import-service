"""Import job model.

Stores durable background jobs created when a user uploads a CSV file.

Job statuses:
  pending    - waiting for a worker to claim
  processing - currently being processed by a worker
  completed  - finished (may still have some failed rows)
  failed     - exhausted all retry attempts

The UNIQUE(owner_id, idempotency_key) constraint prevents a user from
accidentally creating duplicate jobs with the same idempotency key.
Different users may independently use the same key.
"""

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ImportJob(Base):
    __tablename__ = "import_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    source_content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", index=True
    )
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    successful_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)

    available_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    worker_id: Mapped[str] = mapped_column(String(100), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=True)

    created_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[object] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    owner: Mapped["User"] = relationship(back_populates="import_jobs")
    import_rows: Mapped[list["ImportRow"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )

    __table_args__ = (
        # Same user cannot reuse an idempotency key for a different file.
        # Different users may independently use the same key.
        UniqueConstraint(
            "owner_id",
            "idempotency_key",
            name="uq_import_jobs_owner_id_idempotency_key",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ImportJob(id={self.id}, status={self.status!r}, owner_id={self.owner_id})>"

"""Import row model.

Records the processing result of each individual CSV row within an import job.

external_id is nullable because an invalid row may not contain a customer
reference. raw_data preserves the original row so failed rows can be
inspected by the user. customer_id links successfully processed rows to the
customer record they created or updated.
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


class ImportRow(Base):
    __tablename__ = "import_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("import_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=True)
    raw_data: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error_code: Mapped[str] = mapped_column(String(50), nullable=True)
    error_message: Mapped[str] = mapped_column(Text, nullable=True)

    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    processed_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    job: Mapped["ImportJob"] = relationship(back_populates="import_rows")
    customer: Mapped["Customer | None"] = relationship(back_populates="import_rows")

    __table_args__ = (
        # Prevents duplicate row records when a job is retried.
        UniqueConstraint("job_id", "row_number", name="uq_import_rows_job_id_row_number"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ImportRow(id={self.id}, job_id={self.job_id}, row_number={self.row_number}, status={self.status!r})>"

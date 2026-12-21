"""Customer model.

Stores successfully imported customer records.

Each customer belongs to one user. The UNIQUE(owner_id, external_id)
constraint prevents duplicate customers when the same CSV is processed
twice (idempotent processing).
"""

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    phone: Mapped[str] = mapped_column(String(50), nullable=True)

    created_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[object] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    owner: Mapped["User"] = relationship(back_populates="customers")
    import_rows: Mapped[list["ImportRow"]] = relationship(back_populates="customer")

    __table_args__ = (
        # Prevents duplicate customers for the same user on retry.
        UniqueConstraint("owner_id", "external_id", name="uq_customers_owner_id_external_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Customer(id={self.id}, external_id={self.external_id!r}, owner_id={self.owner_id})>"

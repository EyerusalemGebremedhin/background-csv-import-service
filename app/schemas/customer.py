"""Pydantic schemas for customers.

Only safe fields are exposed. No credentials or internal columns are included.
"""

from datetime import datetime

from pydantic import BaseModel

from app.schemas.common import Page


class CustomerDetail(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    owner_id: int
    external_id: str
    name: str
    email: str
    phone: str | None = None
    created_at: datetime
    updated_at: datetime


class CustomerPage(Page[CustomerDetail]):
    pass


__all__ = ["CustomerDetail", "CustomerPage"]
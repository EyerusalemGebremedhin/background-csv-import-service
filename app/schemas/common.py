"""Shared response schemas."""

from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """A paginated collection.

    `total` is the full matching count (ignoring limit/offset) so clients can
    render pagination controls; items is the current page.
    """

    items: list[T]
    total: int
    limit: int
    offset: int


__all__ = ["Page"]
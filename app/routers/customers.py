"""Customer endpoints (Phase 7): list and retrieve one of the user's customers.

Ownership always comes from the authenticated token. Missing or other-owned
customers return 404 (no existence leak).
"""

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import func, select

from app.core.dependencies import CurrentUser, DbSession
from app.models.customer import Customer
from app.schemas.customer import CustomerDetail, CustomerPage

router = APIRouter(prefix="/customers", tags=["customers"])

MAX_PAGE_SIZE = 100


def _customer_detail(customer: Customer) -> CustomerDetail:
    return CustomerDetail(
        id=customer.id,
        owner_id=customer.owner_id,
        external_id=customer.external_id,
        name=customer.name,
        email=customer.email,
        phone=customer.phone,
        created_at=customer.created_at,
        updated_at=customer.updated_at,
    )


def _owned_customer_or_404(db, customer_id: int, user_id: int) -> Customer:
    customer = db.scalar(
        select(Customer).where(
            Customer.id == customer_id, Customer.owner_id == user_id
        )
    )
    if customer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found",
        )
    return customer


@router.get("", response_model=CustomerPage)
def list_customers(
    current_user: CurrentUser,
    db: DbSession,
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
):
    """List the authenticated user's customers, newest first, paginated."""
    owner_filter = Customer.owner_id == current_user.id
    total = db.scalar(select(func.count()).select_from(Customer).where(owner_filter)) or 0
    items = db.scalars(
        select(Customer)
        .where(owner_filter)
        .order_by(Customer.created_at.desc(), Customer.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return CustomerPage(
        items=[_customer_detail(customer) for customer in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{customer_id}", response_model=CustomerDetail)
def get_customer(customer_id: int, current_user: CurrentUser, db: DbSession):
    """Retrieve one customer. 404 if missing or not owned."""
    return _customer_detail(_owned_customer_or_404(db, customer_id, current_user.id))


__all__ = ["router"]
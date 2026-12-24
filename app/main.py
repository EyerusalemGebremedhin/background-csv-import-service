"""FastAPI application entrypoint for the background CSV import service."""

from fastapi import FastAPI, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.routers import auth, customers, imports

app = FastAPI(
    title="Background CSV Import Service",
    version="1.0.0",
    description=(
        "A reliable background CSV import service. Authentication uses "
        "Argon2 password hashing and signed JWT access tokens."
    ),
)


@app.get("/health", tags=["health"])
def health(response: Response):
    """Liveness/readiness probe.

    Verifies that the application can reach the database. Returns 200 when
    the database is reachable, 503 when it is not.
    """
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except SQLAlchemyError:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "degraded", "database": "unreachable"}
    finally:
        db.close()


app.include_router(auth.router, prefix="/api/v1")
app.include_router(imports.router, prefix="/api/v1")
app.include_router(customers.router, prefix="/api/v1")


__all__ = ["app"]

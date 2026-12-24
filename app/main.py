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
def health():
    """Process liveness probe.

    Returns 200 when the application can serve requests. This does not
    check database connectivity so database outages do not restart an
    otherwise healthy process.
    """
    return {"status": "ok"}


@app.get("/health/ready", tags=["health"])
def readiness(response: Response):
    """Database readiness probe.

    Executes a genuine `SELECT 1` against PostgreSQL. Returns 200 when the
    database is reachable, 503 when it is not. Session construction and
    query execution are both guarded so a degraded or misconfigured
    session factory produces 503 rather than an unhandled 500.
    """
    db = None
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except SQLAlchemyError:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "database": "unreachable"}
    finally:
        if db is not None:
            try:
                db.close()
            except SQLAlchemyError:
                # A close failure must not override the intended response.
                pass


app.include_router(auth.router, prefix="/api/v1")
app.include_router(imports.router, prefix="/api/v1")
app.include_router(customers.router, prefix="/api/v1")


__all__ = ["app"]
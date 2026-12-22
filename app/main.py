"""FastAPI application entrypoint for the background CSV import service."""

from fastapi import FastAPI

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
    """Liveness/readiness probe."""
    return {"status": "ok"}


app.include_router(auth.router, prefix="/api/v1")
app.include_router(imports.router, prefix="/api/v1")
app.include_router(customers.router, prefix="/api/v1")


__all__ = ["app"]

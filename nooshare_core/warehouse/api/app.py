"""Warehouse HTTP API application."""

from fastapi import Depends, FastAPI

from nooshare_core.warehouse.api.auth import verify_api_key
from nooshare_core.warehouse.api.routes.market import router as market_router

app = FastAPI(
    title="NooShare Warehouse API",
    description="Read-only market data API for upstream Consumers",
    version="0.1.0",
    dependencies=[Depends(verify_api_key)],
)

app.include_router(market_router, prefix="/api")


@app.get("/health")
def health_check():
    """Health check endpoint (also requires auth)."""
    return {"status": "ok"}

"""API authentication middleware.

Supports two modes:
- Bearer token via Authorization header
- X-API-Key header

The secret key is read from WAREHOUSE_API_SECRET_KEY in .env.
If the key is empty, authentication is disabled (development only).
"""

import hmac

from fastapi import HTTPException, Request, status


async def verify_api_key(request: Request) -> None:
    """Verify API key from Bearer token or X-API-Key header.

    Raises HTTPException(401) if the key is missing or invalid.
    No-op when WAREHOUSE_API_SECRET_KEY is empty (dev mode).
    """
    from nooshare_core.warehouse.config import get_settings

    settings = get_settings()
    secret_key = settings.warehouse_api_secret_key

    if not secret_key:
        # Auth disabled — development mode
        return

    # Try Bearer token first, then X-API-Key header
    provided_key: str | None = None

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        provided_key = auth_header[7:]
    else:
        provided_key = request.headers.get("X-API-Key")

    if not provided_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key. Provide via Authorization: Bearer <key> or X-API-Key header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not hmac.compare_digest(provided_key, secret_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

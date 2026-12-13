"""Database access: engine creation and mapping of outages to 503.

ADR-0004 "Distributed Systems Considerations": while the primary is
unreachable, creates, reads and transitions fail with 503
SERVICE_UNAVAILABLE and change nothing. The service never falls back to a
stale copy for a write.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.errors import ServiceUnavailableError

SCHEMA = "requests"
DATABASE_URL_ENV = "REQUESTS_DATABASE_URL"


def database_url() -> str:
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise RuntimeError(f"{DATABASE_URL_ENV} is not set")
    return url


def create_engine(url: str | None = None, *, pool_size: int = 10) -> AsyncEngine:
    """An asyncpg engine. pool_pre_ping drops connections the server closed."""
    return create_async_engine(
        url or database_url(),
        pool_size=pool_size,
        max_overflow=0,
        pool_pre_ping=True,
        connect_args={"timeout": 5},
    )


def _is_outage(exc: BaseException) -> bool:
    if isinstance(exc, OperationalError | InterfaceError | OSError | TimeoutError):
        return True
    return isinstance(exc, DBAPIError) and exc.connection_invalidated


@asynccontextmanager
async def outage_as_503() -> AsyncIterator[None]:
    """Turn 'database unreachable' into 503 SERVICE_UNAVAILABLE; let other errors through."""
    try:
        yield
    except Exception as exc:
        if _is_outage(exc):
            raise ServiceUnavailableError(
                "The service is temporarily unavailable. Retry with backoff."
            ) from exc
        raise

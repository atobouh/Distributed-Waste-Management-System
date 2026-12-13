"""Fixtures for tests that run against a real PostgreSQL.

Set REQUESTS_TEST_DATABASE_URL to an empty, disposable database, e.g.

    docker run --rm -d -p 55432:5432 -e POSTGRES_USER=dwms \\
        -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=dwms_test postgres:16
    export REQUESTS_TEST_DATABASE_URL=postgresql+asyncpg://dwms@localhost:55432/dwms_test

Without it these tests are skipped, so the unit tests still run anywhere.
The schema is dropped and rebuilt by the real Alembic migration once per run.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import create_engine
from app.errors import LocationsUnavailableError
from app.store import Caller, RequestStore

DB_URL = os.environ.get("REQUESTS_TEST_DATABASE_URL")
SERVICE_DIR = Path(__file__).resolve().parents[2]
TABLES = (
    "requests.idempotency_keys, requests.outbox_events,"
    " requests.spf_request_transitions, requests.spf_requests"
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip = pytest.mark.skip(reason="set REQUESTS_TEST_DATABASE_URL to run integration tests")
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)
            if not DB_URL:
                item.add_marker(skip)


def alembic_config() -> Config:
    cfg = Config(str(SERVICE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(SERVICE_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", (DB_URL or "").replace("%", "%%"))
    return cfg


async def _drop_schema() -> None:
    engine = create_engine(DB_URL, pool_size=1)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS requests CASCADE"))
    await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    """A clean schema built by the real migration, once per test run."""
    if not DB_URL:
        return
    asyncio.run(_drop_schema())
    command.upgrade(alembic_config(), "head")


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_engine(DB_URL, pool_size=40)
    async with eng.begin() as conn:
        await conn.execute(text(f"TRUNCATE {TABLES}"))
    yield eng
    await eng.dispose()


class FakeLocations:
    """Stands in for the Locations service: known ids per tenant, can be 'down'."""

    def __init__(self) -> None:
        self.known: set[tuple[str, uuid.UUID]] = set()
        self.down = False
        self.calls = 0

    def add(self, tenant_id: str, location_id: uuid.UUID) -> None:
        self.known.add((tenant_id, location_id))

    async def exists(self, caller: Caller, location_id: uuid.UUID) -> bool:
        self.calls += 1
        await asyncio.sleep(0.005)  # a network hop, so concurrent creates overlap
        if self.down:
            raise LocationsUnavailableError("The Locations service is unavailable.")
        return (caller.tenant_id, location_id) in self.known


@pytest.fixture
def locations() -> FakeLocations:
    return FakeLocations()


@pytest.fixture
def store(engine: AsyncEngine, locations: FakeLocations) -> RequestStore:
    return RequestStore(engine, locations)


@pytest.fixture
def location(locations: FakeLocations) -> uuid.UUID:
    loc = uuid.uuid4()
    locations.add("district-a", loc)
    return loc


def caller(n: int = 1, tenant: str = "district-a") -> Caller:
    return Caller(tenant_id=tenant, sub=f"user-{n}", correlation_id=f"corr-{n}")


async def fetch(engine: AsyncEngine, sql: str, **params: Any) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(sql), params)).mappings().all())

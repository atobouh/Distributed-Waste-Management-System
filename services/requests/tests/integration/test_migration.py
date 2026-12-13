"""The first migration builds ADR-0004's schema, and can be undone and redone."""

from __future__ import annotations

import asyncio

from alembic import command
from sqlalchemy import text

from app.db import create_engine

from .conftest import DB_URL, alembic_config

EXPECTED_TABLES = {
    "alembic_version",
    "idempotency_keys",
    "outbox_events",
    "spf_request_transitions",
    "spf_requests",
}
EXPECTED_INDEXES = {
    "spf_requests_one_active_per_location",
    "spf_requests_tenant_state_created",
    "outbox_events_unpublished",
    "idempotency_keys_expires_at",
    "spf_request_transitions_request_id_version_key",
    "outbox_events_request_id_version_key",
    "spf_requests_tenant_updated",  # 0002, for listing by updated_at
}


async def _query(sql: str) -> list[tuple[object, ...]]:
    engine = create_engine(DB_URL, pool_size=1)
    async with engine.connect() as conn:
        rows = [tuple(r) for r in (await conn.execute(text(sql))).all()]
    await engine.dispose()
    return rows


def _tables() -> set[str]:
    rows = asyncio.run(_query("SELECT tablename FROM pg_tables WHERE schemaname = 'requests'"))
    return {str(r[0]) for r in rows}


def test_upgrade_creates_every_table_and_index() -> None:
    assert _tables() == EXPECTED_TABLES
    rows = asyncio.run(_query("SELECT indexname FROM pg_indexes WHERE schemaname = 'requests'"))
    assert {str(r[0]) for r in rows} >= EXPECTED_INDEXES


def test_one_active_index_is_partial_on_active_states() -> None:
    [(definition,)] = asyncio.run(
        _query(
            "SELECT indexdef FROM pg_indexes"
            " WHERE indexname = 'spf_requests_one_active_per_location'"
        )
    )
    sql = str(definition)
    assert "UNIQUE INDEX" in sql
    assert "(tenant_id, location_id)" in sql
    for state in ("REQUESTED", "ASSIGNED", "IN_PROGRESS"):
        assert state in sql
    for state in ("COLLECTED", "REJECTED", "CANCELLED"):
        assert state not in sql


def test_alembic_version_lives_in_the_requests_schema() -> None:
    rows = asyncio.run(_query("SELECT version_num FROM requests.alembic_version"))
    assert rows == [("0002",)]


def test_downgrade_then_upgrade_round_trips() -> None:
    cfg = alembic_config()
    command.downgrade(cfg, "base")
    assert _tables() == {"alembic_version"}
    command.upgrade(cfg, "head")
    assert _tables() == EXPECTED_TABLES

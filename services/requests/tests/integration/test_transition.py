"""The shared CAS transition (ADR-0004 "Transition (CAS)" and its Verification rows).

The headline test: twenty operators press Assign on the same request, with the
same If-Match, at the same moment. Exactly one wins; the database holds one
audit row and one event for the new version.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.errors import (
    InvalidTransitionError,
    RequestNotFoundError,
    RequestStateConflictError,
)
from app.store import NewRequest, RequestStore
from app.transitions import RequestState

from .conftest import caller, fetch


async def new_request(store: RequestStore, location: uuid.UUID) -> uuid.UUID:
    out = await store.create(caller(), NewRequest(location))
    return uuid.UUID(out.body["id"])


async def rows_for_version(engine: AsyncEngine, table: str, rid: uuid.UUID, v: int) -> int:
    rows = await fetch(
        engine,
        f"SELECT count(*) AS n FROM requests.{table} WHERE request_id = :r AND version = :v",
        r=rid,
        v=v,
    )
    return int(rows[0]["n"])


async def test_assign_moves_to_version_2_with_audit_row_and_event(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    provider = uuid.uuid4()
    body = await store.transition(caller(2), rid, 1, RequestState.ASSIGNED, provider_id=provider)

    assert (body["state"], body["version"]) == ("ASSIGNED", 2)
    [audit] = await fetch(
        engine, "SELECT * FROM requests.spf_request_transitions WHERE version = 2"
    )
    assert (audit["from_state"], audit["to_state"], audit["actor_id"]) == (
        "REQUESTED",
        "ASSIGNED",
        "user-2",
    )
    [event] = await fetch(engine, "SELECT type FROM requests.outbox_events WHERE version = 2")
    assert event["type"] == "request.state_changed"
    [row] = await fetch(engine, "SELECT provider_id FROM requests.spf_requests")
    assert row["provider_id"] == provider


async def test_twenty_concurrent_assigns_have_exactly_one_winner(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    providers = [uuid.uuid4() for _ in range(20)]
    results = await asyncio.gather(
        *(
            store.transition(caller(n), rid, 1, RequestState.ASSIGNED, provider_id=p)
            for n, p in enumerate(providers)
        ),
        return_exceptions=True,
    )
    winners = [r for r in results if isinstance(r, dict)]
    losers = [r for r in results if isinstance(r, RequestStateConflictError)]

    assert len(winners) == 1 and len(losers) == 19
    assert all(e.extra() == {"current": {"state": "ASSIGNED", "version": 2}} for e in losers)
    assert await rows_for_version(engine, "spf_request_transitions", rid, 2) == 1
    assert await rows_for_version(engine, "outbox_events", rid, 2) == 1
    [row] = await fetch(engine, "SELECT state, version, provider_id FROM requests.spf_requests")
    assert (row["state"], row["version"]) == ("ASSIGNED", 2)
    winner = providers[results.index(winners[0])]
    assert row["provider_id"] == winner  # the stored provider is the winner's, not a mix


async def _wait_until_blocked_on_a_lock(engine: AsyncEngine) -> None:
    for _ in range(250):
        rows = await fetch(
            engine,
            "SELECT count(*) AS n FROM pg_stat_activity"
            " WHERE datname = current_database() AND wait_event_type = 'Lock'",
        )
        if rows[0]["n"]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the transition never waited on the row lock")


async def test_the_where_clause_holds_even_after_a_passed_precheck(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    """Deterministic version of the race: the precheck passes, then someone else commits.

    Another operator's cancel is written but not committed, so our read still sees
    REQUESTED v1 and the precheck allows `assign`. Our UPDATE then waits on the row
    lock. Once the cancel commits, the WHERE clause no longer matches: 0 rows, 409.
    This is why ADR-0004 says the guarantee is the WHERE clause, not the read.
    """
    rid = await new_request(store, location)
    async with engine.connect() as other:
        tx = await other.begin()
        await other.execute(
            text(
                "UPDATE requests.spf_requests SET state = 'CANCELLED', version = 2 WHERE id = :id"
            ),
            {"id": rid},
        )
        ours = asyncio.create_task(store.transition(caller(2), rid, 1, RequestState.ASSIGNED))
        await _wait_until_blocked_on_a_lock(engine)
        await tx.commit()

    with pytest.raises(RequestStateConflictError) as exc:
        await ours
    assert exc.value.extra() == {"current": {"state": "CANCELLED", "version": 2}}
    assert await rows_for_version(engine, "spf_request_transitions", rid, 2) == 0


async def test_stale_if_match_is_a_conflict_even_when_the_action_is_now_invalid(
    store: RequestStore, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    await store.transition(caller(1), rid, 1, RequestState.CANCELLED)
    with pytest.raises(RequestStateConflictError) as exc:  # not INVALID_TRANSITION
        await store.transition(caller(2), rid, 1, RequestState.ASSIGNED)
    assert exc.value.extra() == {"current": {"state": "CANCELLED", "version": 2}}


async def test_invalid_transition_with_current_version_writes_nothing(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    await store.transition(caller(), rid, 1, RequestState.CANCELLED)
    with pytest.raises(InvalidTransitionError):
        await store.transition(caller(), rid, 2, RequestState.ASSIGNED)
    assert await rows_for_version(engine, "spf_request_transitions", rid, 3) == 0
    assert await rows_for_version(engine, "outbox_events", rid, 3) == 0


async def test_another_tenant_sees_404_and_changes_nothing(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    intruder = caller(9, tenant="district-b")
    with pytest.raises(RequestNotFoundError):
        await store.get(intruder, rid)
    with pytest.raises(RequestNotFoundError):
        await store.transition(intruder, rid, 1, RequestState.CANCELLED)
    [row] = await fetch(engine, "SELECT state, version FROM requests.spf_requests")
    assert (row["state"], row["version"]) == ("REQUESTED", 1)


async def test_a_failed_event_insert_rolls_back_the_state_change(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    """Atomicity: if the outbox row cannot be written, the transition did not happen."""
    rid = await new_request(store, location)
    async with engine.begin() as conn:  # occupy (request_id, version 2) in the outbox
        await conn.execute(
            text(
                "INSERT INTO requests.outbox_events"
                " (event_id, type, tenant_id, request_id, version, payload)"
                " VALUES (gen_random_uuid(), 'request.state_changed', 'district-a', :id, 2,"
                " '{}'::jsonb)"
            ),
            {"id": rid},
        )
    with pytest.raises(IntegrityError):
        await store.transition(caller(), rid, 1, RequestState.ASSIGNED)

    [row] = await fetch(engine, "SELECT state, version FROM requests.spf_requests")
    assert (row["state"], row["version"]) == ("REQUESTED", 1)
    assert await rows_for_version(engine, "spf_request_transitions", rid, 2) == 0


async def test_get_returns_the_version_used_as_etag(
    store: RequestStore, location: uuid.UUID
) -> None:
    rid = await new_request(store, location)
    await store.transition(caller(), rid, 1, RequestState.ASSIGNED, provider_id=uuid.uuid4())
    body = await store.get(caller(), rid)
    assert (body["state"], body["version"]) == ("ASSIGNED", 2)

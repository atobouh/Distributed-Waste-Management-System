"""Feature 30: creating a request (ADR-0004 "Create" and its Verification rows)."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import create_engine
from app.errors import (
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    LocationsUnavailableError,
    ServiceUnavailableError,
    ValidationError,
)
from app.store import NewRequest, Outcome, RequestStore
from app.transitions import RequestState

from .conftest import FakeLocations, caller, fetch

KEY = "01HVXL7Q2M3N4P5R6S7T8V9W0X"


async def count_requests(engine: AsyncEngine) -> int:
    rows = await fetch(engine, "SELECT count(*) AS n FROM requests.spf_requests")
    return int(rows[0]["n"])


async def test_create_writes_request_audit_row_and_event_together(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    out = await store.create(caller(), NewRequest(location, "HIGH", "Overflowing bins."), KEY)

    assert out.status == 201 and not out.replayed
    assert out.body["state"] == "REQUESTED" and out.body["version"] == 1
    assert out.body["requested_by"] == "user-1" and out.body["tenant_id"] == "district-a"
    assert out.headers == {"Location": f"/v1/api/requests/{out.body['id']}", "ETag": '"1"'}

    [audit] = await fetch(engine, "SELECT * FROM requests.spf_request_transitions")
    assert (audit["from_state"], audit["to_state"], audit["version"]) == (None, "REQUESTED", 1)
    assert (audit["actor_id"], audit["correlation_id"]) == ("user-1", "corr-1")

    [event] = await fetch(engine, "SELECT * FROM requests.outbox_events")
    raw = event["payload"]
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    assert event["type"] == "request.created" and event["published_at"] is None
    assert payload["event_id"] == str(event["event_id"])
    assert payload["from_state"] is None and payload["version"] == 1
    assert payload["request_id"] == out.body["id"]


async def test_same_key_and_body_replays_the_stored_201(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    first = await store.create(caller(), NewRequest(location), KEY)
    again = await store.create(caller(), NewRequest(location), KEY)

    assert again.replayed
    assert (again.status, again.body, again.headers) == (first.status, first.body, first.headers)
    assert await count_requests(engine) == 1


async def test_same_key_with_another_body_is_422(store: RequestStore, location: uuid.UUID) -> None:
    await store.create(caller(), NewRequest(location), KEY)
    with pytest.raises(IdempotencyKeyReusedError) as exc:
        await store.create(caller(), NewRequest(location, priority="HIGH"), KEY)
    assert exc.value.status_code == 422


async def test_keys_are_scoped_to_the_user(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    await store.create(caller(1), NewRequest(location), KEY)
    other = await store.create(caller(2), NewRequest(location), KEY)
    # Not a replay of user 1's answer: user 2 meets the one-active rule instead.
    assert (other.status, other.replayed) == (409, False)


async def test_keyless_retry_gets_409_with_the_existing_id(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    first = await store.create(caller(), NewRequest(location))
    retry = await store.create(caller(), NewRequest(location))

    assert retry.status == 409
    assert retry.body["code"] == "ACTIVE_REQUEST_EXISTS"
    assert retry.body["existing_request_id"] == first.body["id"]
    assert await count_requests(engine) == 1


async def test_concurrent_creates_for_one_location_give_exactly_one_request(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    """Twenty agents report the same site at once, each with its own key."""
    results = await asyncio.gather(
        *(
            store.create(caller(n), NewRequest(location), f"key-{n:02d}-{'x' * 12}")
            for n in range(20)
        )
    )
    created = [r for r in results if r.status == 201]
    refused = [r for r in results if r.status == 409]

    assert len(created) == 1 and len(refused) == 19
    assert {r.body["existing_request_id"] for r in refused} == {created[0].body["id"]}
    assert await count_requests(engine) == 1
    rows = await fetch(engine, "SELECT count(*) AS n FROM requests.outbox_events")
    assert rows[0]["n"] == 1


async def test_concurrent_calls_with_one_key_create_one_request(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    """A client that fires the same keyed call ten times at once (double taps, retries)."""
    results = await asyncio.gather(
        *(store.create(caller(), NewRequest(location), KEY) for _ in range(10)),
        return_exceptions=True,
    )
    outcomes = [r for r in results if isinstance(r, Outcome)]
    others = [r for r in results if not isinstance(r, Outcome)]

    assert all(isinstance(e, IdempotencyInProgressError) for e in others)
    assert {o.status for o in outcomes} == {201}
    assert len({o.body["id"] for o in outcomes}) == 1
    assert await count_requests(engine) == 1


async def test_unknown_location_is_404_and_the_404_is_replayed(
    store: RequestStore, engine: AsyncEngine, locations: FakeLocations
) -> None:
    missing = uuid.uuid4()
    first = await store.create(caller(), NewRequest(missing), KEY)
    assert (first.status, first.body["code"]) == (404, "LOCATION_NOT_FOUND")

    locations.add("district-a", missing)  # the location appears later...
    again = await store.create(caller(), NewRequest(missing), KEY)
    # ...but the same key still answers what it answered first (ADR-0004).
    assert (again.status, again.replayed) == (404, True)
    assert await count_requests(engine) == 0


async def test_locations_down_stores_nothing_and_releases_the_key(
    store: RequestStore, engine: AsyncEngine, locations: FakeLocations, location: uuid.UUID
) -> None:
    locations.down = True
    with pytest.raises(LocationsUnavailableError) as exc:
        await store.create(caller(), NewRequest(location), KEY)
    assert exc.value.status_code == 503
    assert await count_requests(engine) == 0
    assert await fetch(engine, "SELECT * FROM requests.idempotency_keys") == []

    locations.down = False
    retry = await store.create(caller(), NewRequest(location), KEY)
    assert (retry.status, retry.replayed) == (201, False)


async def test_a_crashed_attempt_is_taken_over_after_its_lock_expires(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    new = NewRequest(location)
    async with engine.begin() as conn:  # what a replica that died mid-create leaves behind
        await conn.execute(
            text(
                "INSERT INTO requests.idempotency_keys (tenant_id, user_id, key, request_hash,"
                " status, locked_until, expires_at) VALUES ('district-a', 'user-1', :key,"
                " :hash, 'IN_PROGRESS', now() - interval '1 second', now() + interval '1 day')"
            ),
            {"key": KEY, "hash": new.request_hash()},
        )
    out = await store.create(caller(), new, KEY)
    assert out.status == 201


async def test_a_live_attempt_blocks_the_same_key(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    new = NewRequest(location)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO requests.idempotency_keys (tenant_id, user_id, key, request_hash,"
                " status, locked_until, expires_at) VALUES ('district-a', 'user-1', :key,"
                " :hash, 'IN_PROGRESS', now() + interval '30 seconds', now() + interval '1 day')"
            ),
            {"key": KEY, "hash": new.request_hash()},
        )
    with pytest.raises(IdempotencyInProgressError):
        await store.create(caller(), new, KEY)


async def test_an_expired_key_counts_as_new(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID
) -> None:
    await store.create(caller(), NewRequest(location), KEY)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE requests.idempotency_keys SET expires_at = now() - interval '1 second'")
        )
    # A different body would be 422 if the old key were still honoured.
    out = await store.create(caller(), NewRequest(location, priority="LOW"), KEY)
    assert (out.status, out.body["code"]) == (409, "ACTIVE_REQUEST_EXISTS")


async def test_a_closed_request_frees_its_location(
    store: RequestStore, location: uuid.UUID
) -> None:
    first = await store.create(caller(), NewRequest(location))
    await store.transition(caller(), uuid.UUID(first.body["id"]), 1, RequestState.CANCELLED)
    second = await store.create(caller(), NewRequest(location))
    assert second.status == 201 and second.body["id"] != first.body["id"]


async def test_the_one_active_rule_is_per_tenant(
    store: RequestStore, locations: FakeLocations, location: uuid.UUID
) -> None:
    locations.add("district-b", location)
    a = await store.create(caller(tenant="district-a"), NewRequest(location))
    b = await store.create(caller(tenant="district-b"), NewRequest(location))
    assert (a.status, b.status) == (201, 201)


@pytest.mark.parametrize("key", ["short", "x" * 65, " padded-key-1234567 ", "tab\tkey-123456789"])
async def test_malformed_key_is_422_and_nothing_is_stored(
    store: RequestStore, engine: AsyncEngine, location: uuid.UUID, key: str
) -> None:
    with pytest.raises(ValidationError):
        await store.create(caller(), NewRequest(location), key)
    assert await count_requests(engine) == 0


async def test_database_down_is_503(locations: FakeLocations, location: uuid.UUID) -> None:
    dead = create_engine("postgresql+asyncpg://dwms@127.0.0.1:1/none", pool_size=1)
    store = RequestStore(dead, locations)
    with pytest.raises(ServiceUnavailableError) as exc:
        await store.create(caller(), NewRequest(location), KEY)
    assert exc.value.status_code == 503
    with pytest.raises(ServiceUnavailableError):
        await store.get(caller(), uuid.uuid4())
    await dead.dispose()

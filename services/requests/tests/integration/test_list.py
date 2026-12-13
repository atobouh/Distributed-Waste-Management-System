"""GET /v1/api/requests for the SPF queue (Feature 41, sas-bergson#304).

The point of these tests is paging while the data changes: the queue lists
requests while operators keep assigning and cancelling them.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import create_engine
from app.errors import ServiceUnavailableError, ValidationError
from app.store import ListFilter, NewRequest, RequestStore
from app.transitions import RequestState

from .conftest import FakeLocations, caller, fetch

REQUESTED = frozenset({RequestState.REQUESTED})


async def make(
    store: RequestStore, locations: FakeLocations, n: int, tenant: str = "district-a"
) -> list[str]:
    ids = []
    for _ in range(n):
        loc = uuid.uuid4()
        locations.add(tenant, loc)
        out = await store.create(caller(tenant=tenant), NewRequest(loc))
        ids.append(out.body["id"])
    return ids


async def db_now(engine: AsyncEngine) -> datetime:
    [row] = await fetch(engine, "SELECT now() AS t")
    value: datetime = row["t"]
    return value


async def all_pages(store: RequestStore, filters: ListFilter) -> list[str]:
    seen: list[str] = []
    cursor = None
    while True:
        page = await store.list_requests(caller(), filters, cursor)
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return seen


async def test_pages_cover_every_request_once_oldest_first(
    store: RequestStore, locations: FakeLocations
) -> None:
    ids = await make(store, locations, 5)
    assert await all_pages(store, ListFilter(limit=2)) == ids


async def test_only_the_callers_tenant_is_listed(
    store: RequestStore, locations: FakeLocations
) -> None:
    mine = await make(store, locations, 2)
    await make(store, locations, 3, tenant="district-b")
    page = await store.list_requests(caller(), ListFilter())
    assert [r["id"] for r in page["items"]] == mine
    assert {r["tenant_id"] for r in page["items"]} == {"district-a"}


async def test_filters_by_states_and_location(
    store: RequestStore, locations: FakeLocations, engine: AsyncEngine
) -> None:
    a, b, c = await make(store, locations, 3)
    await store.transition(caller(), uuid.UUID(b), 1, RequestState.CANCELLED)

    active = ListFilter(states=frozenset({RequestState.REQUESTED, RequestState.ASSIGNED}))
    assert await all_pages(store, active) == [a, c]
    cancelled = ListFilter(states=frozenset({RequestState.CANCELLED}))
    assert await all_pages(store, cancelled) == [b]

    [row] = await fetch(
        engine, "SELECT location_id FROM requests.spf_requests WHERE id = :i", i=uuid.UUID(c)
    )
    assert await all_pages(store, ListFilter(location_id=row["location_id"])) == [c]


async def test_a_request_leaving_the_filter_between_pages_skips_no_other(
    store: RequestStore, locations: FakeLocations
) -> None:
    """Offset paging would skip r3 here: r1 leaves the filter, so everything shifts up."""
    r1, r2, r3, r4 = await make(store, locations, 4)
    first = await store.list_requests(caller(), ListFilter(states=REQUESTED, limit=2))
    assert [r["id"] for r in first["items"]] == [r1, r2]

    await store.transition(caller(), uuid.UUID(r1), 1, RequestState.CANCELLED)

    second = await store.list_requests(
        caller(), ListFilter(states=REQUESTED, limit=2), first["next_cursor"]
    )
    assert [r["id"] for r in second["items"]] == [r3, r4]
    assert second["next_cursor"] is None


async def test_a_change_during_paging_is_not_lost_when_following_updates(
    store: RequestStore, locations: FakeLocations, engine: AsyncEngine
) -> None:
    """The bug fixed on #304: ordered by created_at, r1's change would never be seen.

    With updated_since the order is updated_at, so a request changed on an earlier
    page moves to the end and arrives again, with its new version.
    """
    since = await db_now(engine)
    r1, r2, r3 = await make(store, locations, 3)
    following = ListFilter(updated_since=since, limit=2)

    first = await store.list_requests(caller(), following)
    assert [r["id"] for r in first["items"]] == [r1, r2]

    await store.transition(
        caller(), uuid.UUID(r1), 1, RequestState.ASSIGNED, provider_id=uuid.uuid4()
    )

    second = await store.list_requests(caller(), following, first["next_cursor"])
    assert [(r["id"], r["version"]) for r in second["items"]] == [(r3, 1), (r1, 2)]


async def test_updated_since_only_returns_later_changes(
    store: RequestStore, locations: FakeLocations, engine: AsyncEngine
) -> None:
    old, untouched = await make(store, locations, 2)
    since = await db_now(engine)
    await store.transition(caller(), uuid.UUID(old), 1, RequestState.CANCELLED)
    [new] = await make(store, locations, 1)
    assert await all_pages(store, ListFilter(updated_since=since)) == [old, new]


async def test_a_cursor_only_works_with_its_own_filters(
    store: RequestStore, locations: FakeLocations
) -> None:
    await make(store, locations, 3)
    page = await store.list_requests(caller(), ListFilter(states=REQUESTED, limit=1))
    with pytest.raises(ValidationError):
        await store.list_requests(caller(), ListFilter(limit=1), page["next_cursor"])
    # Changing only the page size is allowed.
    more = await store.list_requests(
        caller(), ListFilter(states=REQUESTED, limit=5), page["next_cursor"]
    )
    assert len(more["items"]) == 2


@pytest.mark.parametrize("cursor", ["not-a-cursor", "", "eyJmIjoxfQ", "%%%"])
async def test_malformed_cursor_is_422(store: RequestStore, cursor: str) -> None:
    with pytest.raises(ValidationError):
        await store.list_requests(caller(), ListFilter(), cursor)


async def test_a_cursor_cannot_reach_another_tenant(
    store: RequestStore, locations: FakeLocations
) -> None:
    await make(store, locations, 3)
    mine = await make(store, locations, 2, tenant="district-b")
    page = await store.list_requests(caller(), ListFilter(limit=1))
    other = await store.list_requests(
        caller(tenant="district-b"), ListFilter(limit=1), page["next_cursor"]
    )
    assert {r["tenant_id"] for r in other["items"]} <= {"district-b"}
    assert {r["id"] for r in other["items"]} <= set(mine)


@pytest.mark.parametrize("limit", [0, 501, -1])
def test_limit_out_of_range_is_422(limit: int) -> None:
    with pytest.raises(ValidationError):
        ListFilter(limit=limit)


def test_updated_since_without_time_zone_is_422() -> None:
    with pytest.raises(ValidationError):
        ListFilter(updated_since=datetime(2026, 12, 13, 8, 0))


async def test_database_down_is_503(locations: FakeLocations) -> None:
    dead = create_engine("postgresql+asyncpg://dwms@127.0.0.1:1/none", pool_size=1)
    with pytest.raises(ServiceUnavailableError):
        await RequestStore(dead, locations).list_requests(caller(), ListFilter())
    await dead.dispose()

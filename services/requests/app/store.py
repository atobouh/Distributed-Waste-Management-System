"""Persistence for SPF requests: creation (Feature 30) and the shared CAS transition.

Each public method follows ADR-0004 "Implementation Design" step by step; the
step numbers in the comments refer to it. Every guarantee is enforced by
PostgreSQL, so any number of replicas can run this code without coordinating:

- one active request per location: the partial unique index
  `spf_requests_one_active_per_location`
- one winner per transition: the WHERE clause of CAS_UPDATE_SQL
- no change without its audit row and event: one transaction per change

The HTTP layer (next) verifies the token and the role, validates the body and
renders what this module returns or raises.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.cas import CAS_UPDATE_SQL, CurrentRow, cas_miss_error, format_etag, precheck
from app.db import outage_as_503
from app.errors import (
    IdempotencyInProgressError,
    IdempotencyKeyReusedError,
    RequestNotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from app.transitions import ACTIVE_STATES, RequestState

PRIORITIES = frozenset({"LOW", "NORMAL", "HIGH"})
NOTES_MAX = 1000
KEY_MIN, KEY_MAX = 16, 64
LIMIT_MIN, LIMIT_MAX, LIMIT_DEFAULT = 1, 500, 100
ONE_ACTIVE_INDEX = "spf_requests_one_active_per_location"
_ACTIVE_SQL_LIST = ", ".join(f"'{s.value}'" for s in sorted(ACTIVE_STATES))


@dataclass(frozen=True)
class Caller:
    """Who is acting. tenant_id and sub come only from the verified token."""

    tenant_id: str
    sub: str
    correlation_id: str


@dataclass(frozen=True)
class NewRequest:
    """A validated create body (ADR-0004 `POST /v1/api/requests`)."""

    location_id: uuid.UUID
    priority: str = "NORMAL"
    notes: str | None = None

    def __post_init__(self) -> None:
        if self.priority not in PRIORITIES:
            raise ValidationError("priority must be LOW, NORMAL or HIGH.")
        if self.notes is not None and len(self.notes) > NOTES_MAX:
            raise ValidationError(f"notes must be at most {NOTES_MAX} characters.")

    def request_hash(self) -> str:
        """SHA-256 of the body as JSON with sorted keys, no whitespace, defaults applied."""
        canonical = {
            "location_id": str(self.location_id),
            "notes": self.notes,
            "priority": self.priority,
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Outcome:
    """A stored create response: 201, 404 LOCATION_NOT_FOUND or 409 ACTIVE_REQUEST_EXISTS.

    These are the outcomes ADR-0004 keeps under an idempotency key and replays
    unchanged. `replayed` tells the HTTP layer the answer came from the store.
    """

    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    replayed: bool = False


class LocationChecker(Protocol):
    """Asks the Locations service whether a location exists in the caller's tenant.

    Returns False for 404. Raises LocationsUnavailableError on a timeout, a
    connection error or a 5xx (ADR-0004 "Create", step 3).
    """

    async def exists(self, caller: Caller, location_id: uuid.UUID) -> bool: ...


@dataclass(frozen=True)
class ListFilter:
    """Filters of GET /v1/api/requests. The tenant is never a filter: it is the caller's."""

    states: frozenset[RequestState] = frozenset()
    location_id: uuid.UUID | None = None
    updated_since: datetime | None = None
    limit: int = LIMIT_DEFAULT

    def __post_init__(self) -> None:
        if not LIMIT_MIN <= self.limit <= LIMIT_MAX:
            raise ValidationError(f"limit must be between {LIMIT_MIN} and {LIMIT_MAX}.")
        if self.updated_since is not None and self.updated_since.tzinfo is None:
            raise ValidationError("updated_since must include a time zone, e.g. Z.")

    @property
    def order_column(self) -> str:
        """created_at (longest wait first), or updated_at when following changes."""
        return "created_at" if self.updated_since is None else "updated_at"

    def fingerprint(self) -> str:
        """Identifies the filters a cursor was issued for (limit may change between pages)."""
        canonical = {
            "states": sorted(s.value for s in self.states),
            "location_id": None if self.location_id is None else str(self.location_id),
            "updated_since": None if self.updated_since is None else _iso(self.updated_since),
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def encode_cursor(filters: ListFilter, position: datetime, request_id: uuid.UUID) -> str:
    """An opaque keyset cursor: where the last page ended, plus the filters it belongs to.

    It holds only an instant and an id of the caller's own tenant, and is always
    applied together with the tenant filter, so editing it cannot reach other tenants.
    """
    raw = json.dumps(
        {"f": filters.fingerprint(), "p": _iso(position), "id": str(request_id)},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(filters: ListFilter, cursor: str) -> tuple[datetime, uuid.UUID]:
    invalid = ValidationError("cursor is malformed or was issued for other filters.")
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        position = datetime.fromisoformat(data["p"])
        request_id = uuid.UUID(data["id"])
        fingerprint = data["f"]
    except (binascii.Error, ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise invalid from None
    if fingerprint != filters.fingerprint() or position.tzinfo is None:
        raise invalid
    return position, request_id


def parse_request_id(raw: str) -> uuid.UUID:
    """A path id that is not a UUID is 422 VALIDATION_ERROR (ADR-0004 "Conventions")."""
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        raise ValidationError("request_id must be a UUID.") from None


def check_idempotency_key(key: str) -> None:
    if not KEY_MIN <= len(key) <= KEY_MAX or not key.isprintable() or key.strip() != key:
        raise ValidationError(
            f"X-Idempotency-Key must be {KEY_MIN}-{KEY_MAX} printable characters."
        )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def representation(row: Any) -> dict[str, Any]:
    """The `SpfRequest` representation. provider_id and reason arrive with Features 31/34."""
    return {
        "id": str(row["id"]),
        "tenant_id": row["tenant_id"],
        "location_id": str(row["location_id"]),
        "state": row["state"],
        "priority": row["priority"],
        "notes": row["notes"],
        "requested_by": row["requested_by"],
        "version": row["version"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _error_body(caller: Caller, code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "request_id": caller.correlation_id, **extra}


def _json(value: Any) -> Any:
    """asyncpg returns jsonb as text unless a codec is set."""
    return json.loads(value) if isinstance(value, str) else value


def _constraint_name(exc: IntegrityError) -> str | None:
    cause = exc.orig.__cause__ if exc.orig is not None else None
    return getattr(cause, "constraint_name", None)


class RequestStore:
    def __init__(
        self,
        engine: AsyncEngine,
        locations: LocationChecker,
        *,
        key_ttl_hours: int = 24,
        key_lock_seconds: int = 30,
    ) -> None:
        self._engine = engine
        self._locations = locations
        self._key_ttl_hours = key_ttl_hours
        self._key_lock_seconds = key_lock_seconds

    # ------------------------------------------------------------------ read

    async def get(self, caller: Caller, request_id: uuid.UUID) -> dict[str, Any]:
        """The request, or 404 when it is not in the caller's tenant (never 403)."""
        async with outage_as_503(), self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM requests.spf_requests"
                            " WHERE id = :id AND tenant_id = :tenant_id"
                        ),
                        {"id": request_id, "tenant_id": caller.tenant_id},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise RequestNotFoundError(f"Request {request_id} not found.")
        return representation(row)

    async def list_requests(
        self, caller: Caller, filters: ListFilter, cursor: str | None = None
    ) -> dict[str, Any]:
        """One page of the caller's tenant's requests (GET /v1/api/requests).

        Keyset paging on (order column, id): a request that changes between two
        pages may move, but it never makes another request be skipped or repeated.
        """
        order = filters.order_column  # a fixed column name, never client text
        where = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": caller.tenant_id, "limit": filters.limit + 1}
        if filters.states:
            where.append("state = ANY(CAST(:states AS text[]))")
            params["states"] = sorted(s.value for s in filters.states)
        if filters.location_id is not None:
            where.append("location_id = :location_id")
            params["location_id"] = filters.location_id
        if filters.updated_since is not None:
            where.append("updated_at > :updated_since")
            params["updated_since"] = filters.updated_since
        if cursor is not None:
            params["after_position"], params["after_id"] = decode_cursor(filters, cursor)
            where.append(f"({order}, id) > (:after_position, :after_id)")

        async with outage_as_503(), self._engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM requests.spf_requests"
                            f" WHERE {' AND '.join(where)}"
                            f" ORDER BY {order}, id LIMIT :limit"
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
        page, more = rows[: filters.limit], len(rows) > filters.limit
        next_cursor = encode_cursor(filters, page[-1][order], page[-1]["id"]) if more else None
        return {"items": [representation(r) for r in page], "next_cursor": next_cursor}

    # ---------------------------------------------------------------- create

    async def create(
        self, caller: Caller, new: NewRequest, idempotency_key: str | None = None
    ) -> Outcome:
        """ADR-0004 "Create", steps 2-6 (step 1, authentication and validation, is done)."""
        key = idempotency_key
        if key is not None:
            check_idempotency_key(key)
        request_hash = new.request_hash()

        async with outage_as_503():
            if key is not None:  # step 2
                stored = await self._reserve_key(caller, key, request_hash)
                if stored is not None:
                    return stored

            try:  # step 3
                found = await self._locations.exists(caller, new.location_id)
            except BaseException:
                # LocationsUnavailableError or anything unexpected: store nothing and
                # release the key, so a retry with the same key can succeed later.
                if key is not None:
                    await self._release_key(caller, key)
                raise

            if not found:
                outcome = Outcome(
                    404,
                    _error_body(
                        caller,
                        "LOCATION_NOT_FOUND",
                        f"Location {new.location_id} was not found.",
                    ),
                )
                if key is not None:  # step 5, outside the insert transaction
                    async with self._engine.begin() as conn:
                        await self._complete_key(conn, caller, key, outcome, None)
                return outcome

            # Step 4. If the active request found by the unique index was closed in
            # the meantime, ADR-0004 retries the transaction once.
            for _ in range(2):
                outcome_or_none = await self._insert(caller, new, key)
                if outcome_or_none is not None:
                    return outcome_or_none

            if key is not None:
                await self._release_key(caller, key)
        raise ServiceUnavailableError("The location changed during the request. Retry.")

    async def _insert(self, caller: Caller, new: NewRequest, key: str | None) -> Outcome | None:
        try:
            async with self._engine.begin() as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                "INSERT INTO requests.spf_requests"
                                " (tenant_id, location_id, priority, notes, requested_by)"
                                " VALUES (:tenant_id, :location_id, :priority, :notes, :sub)"
                                " RETURNING *"
                            ),
                            {
                                "tenant_id": caller.tenant_id,
                                "location_id": new.location_id,
                                "priority": new.priority,
                                "notes": new.notes,
                                "sub": caller.sub,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )
                await self._record_change(conn, caller, row, from_state=None, reason=None)
                body = representation(row)
                outcome = Outcome(
                    201,
                    body,
                    {
                        "Location": f"/v1/api/requests/{body['id']}",
                        "ETag": format_etag(row["version"]),
                    },
                )
                if key is not None:  # step 5: commits together with the request
                    await self._complete_key(conn, caller, key, outcome, row["id"])
                return outcome
        except IntegrityError as exc:
            if _constraint_name(exc) != ONE_ACTIVE_INDEX:
                raise

        async with self._engine.begin() as conn:
            existing = (
                await conn.execute(
                    text(
                        "SELECT id FROM requests.spf_requests"
                        " WHERE tenant_id = :tenant_id AND location_id = :location_id"
                        f" AND state IN ({_ACTIVE_SQL_LIST})"
                    ),
                    {"tenant_id": caller.tenant_id, "location_id": new.location_id},
                )
            ).scalar_one_or_none()
            if existing is None:
                return None
            outcome = Outcome(
                409,
                _error_body(
                    caller,
                    "ACTIVE_REQUEST_EXISTS",
                    "This location already has an active request.",
                    existing_request_id=str(existing),
                ),
            )
            if key is not None:
                await self._complete_key(conn, caller, key, outcome, None)
            return outcome

    # ------------------------------------------------------------ transition

    async def transition(
        self,
        caller: Caller,
        request_id: uuid.UUID,
        expected_version: int,
        to_state: RequestState,
        *,
        provider_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """ADR-0004 "Transition (CAS)", steps 3-5, for Features 31, 33 and 34.

        The caller has parsed If-Match into `expected_version` and checked the
        owning feature's guard (provider capacity, creator-only cancel, ...).
        """
        async with outage_as_503():
            async with self._engine.connect() as conn:  # step 3: precise errors only
                current = await self._current(conn, caller, request_id)
            from_state = precheck(str(request_id), current, expected_version, to_state)  # 3-4

            async with self._engine.begin() as conn:  # step 5: the guarantee
                row = (
                    (
                        await conn.execute(
                            text(CAS_UPDATE_SQL),
                            {
                                "to_state": to_state.value,
                                "provider_id": provider_id,
                                "reason": reason,
                                "request_id": request_id,
                                "tenant_id": caller.tenant_id,
                                "from_state": from_state.value,
                                "expected_version": expected_version,
                            },
                        )
                    )
                    .mappings()
                    .first()
                )
                if row is not None:
                    await self._record_change(
                        conn, caller, row, from_state=from_state, reason=reason
                    )

            if row is None:  # 0 rows: someone else won between the read and the update
                async with self._engine.connect() as conn:
                    current = await self._current(conn, caller, request_id)
                raise cas_miss_error(str(request_id), current)
        return representation(row)

    async def _current(
        self, conn: AsyncConnection, caller: Caller, request_id: uuid.UUID
    ) -> CurrentRow | None:
        row = (
            await conn.execute(
                text(
                    "SELECT state, version FROM requests.spf_requests"
                    " WHERE id = :id AND tenant_id = :tenant_id"
                ),
                {"id": request_id, "tenant_id": caller.tenant_id},
            )
        ).first()
        return None if row is None else CurrentRow(RequestState(row.state), row.version)

    # ------------------------------------------------- audit row + outbox event

    async def _record_change(
        self,
        conn: AsyncConnection,
        caller: Caller,
        row: Any,
        *,
        from_state: RequestState | None,
        reason: str | None,
    ) -> None:
        """Audit row and outbox event for the new version, in the caller's transaction."""
        event_id = uuid.uuid4()
        event_type = "request.created" if from_state is None else "request.state_changed"
        payload = {
            "event_id": str(event_id),
            "type": event_type,
            "occurred_at": _iso(row["updated_at"]),
            "tenant_id": caller.tenant_id,
            "request_id": str(row["id"]),
            "location_id": str(row["location_id"]),
            "from_state": None if from_state is None else from_state.value,
            "to_state": row["state"],
            "version": row["version"],
            "actor_id": caller.sub,
            "correlation_id": caller.correlation_id,
        }
        await conn.execute(
            text(
                "INSERT INTO requests.spf_request_transitions"
                " (request_id, tenant_id, from_state, to_state, version, actor_id,"
                "  correlation_id, reason)"
                " VALUES (:request_id, :tenant_id, :from_state, :to_state, :version,"
                "  :actor_id, :correlation_id, :reason)"
            ),
            {
                "request_id": row["id"],
                "tenant_id": caller.tenant_id,
                "from_state": payload["from_state"],
                "to_state": row["state"],
                "version": row["version"],
                "actor_id": caller.sub,
                "correlation_id": caller.correlation_id,
                "reason": reason,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO requests.outbox_events"
                " (event_id, type, tenant_id, request_id, version, payload)"
                " VALUES (:event_id, :type, :tenant_id, :request_id, :version,"
                "  CAST(:payload AS jsonb))"
            ),
            {
                "event_id": event_id,
                "type": event_type,
                "tenant_id": caller.tenant_id,
                "request_id": row["id"],
                "version": row["version"],
                "payload": json.dumps(payload),
            },
        )

    # ------------------------------------------------------ idempotency keys

    def _key_params(self, caller: Caller, key: str) -> dict[str, Any]:
        return {"tenant_id": caller.tenant_id, "sub": caller.sub, "key": key}

    async def _reserve_key(self, caller: Caller, key: str, request_hash: str) -> Outcome | None:
        """Step 2. Returns a stored outcome to replay, or None once the key is ours."""
        params = {
            **self._key_params(caller, key),
            "hash": request_hash,
            "lock_seconds": self._key_lock_seconds,
            "ttl_hours": self._key_ttl_hours,
        }
        where = "tenant_id = :tenant_id AND user_id = :sub AND key = :key"
        for _ in range(2):  # a released key can vanish between the insert and the read
            async with self._engine.begin() as conn:
                # An expired key that cleanup has not removed yet counts as absent.
                await conn.execute(
                    text(
                        f"DELETE FROM requests.idempotency_keys WHERE {where}"
                        " AND expires_at < now()"
                    ),
                    params,
                )
                reserved = (
                    await conn.execute(
                        text(
                            "INSERT INTO requests.idempotency_keys"
                            " (tenant_id, user_id, key, request_hash, status, locked_until,"
                            "  expires_at)"
                            " VALUES (:tenant_id, :sub, :key, :hash, 'IN_PROGRESS',"
                            "  now() + make_interval(secs => :lock_seconds),"
                            "  now() + make_interval(hours => :ttl_hours))"
                            " ON CONFLICT (tenant_id, user_id, key) DO NOTHING"
                            " RETURNING key"
                        ),
                        params,
                    )
                ).first()
                if reserved is not None:
                    return None

                existing = (
                    (
                        await conn.execute(
                            text(
                                "SELECT request_hash, status, locked_until > now() AS locked,"
                                " response_status, response_headers, response_body"
                                f" FROM requests.idempotency_keys WHERE {where}"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .first()
                )
                if existing is None:
                    continue
                if existing["request_hash"] != request_hash:
                    raise IdempotencyKeyReusedError(
                        "This idempotency key was already used with a different body."
                    )
                if existing["status"] == "COMPLETED":
                    return Outcome(
                        existing["response_status"],
                        _json(existing["response_body"]),
                        _json(existing["response_headers"]) or {},
                        replayed=True,
                    )
                if existing["locked"]:
                    raise IdempotencyInProgressError(
                        "A call with this idempotency key is still running. Retry shortly."
                    )
                # The earlier attempt crashed and its lock expired: take the key over.
                taken = (
                    await conn.execute(
                        text(
                            "UPDATE requests.idempotency_keys"
                            " SET locked_until = now() + make_interval(secs => :lock_seconds)"
                            f" WHERE {where} AND status = 'IN_PROGRESS'"
                            " AND locked_until <= now() RETURNING key"
                        ),
                        params,
                    )
                ).first()
                if taken is None:
                    raise IdempotencyInProgressError(
                        "A call with this idempotency key is still running. Retry shortly."
                    )
                return None
        raise IdempotencyInProgressError("This idempotency key is busy. Retry shortly.")

    async def _complete_key(
        self,
        conn: AsyncConnection,
        caller: Caller,
        key: str,
        outcome: Outcome,
        request_id: uuid.UUID | None,
    ) -> None:
        await conn.execute(
            text(
                "UPDATE requests.idempotency_keys"
                " SET status = 'COMPLETED', locked_until = NULL,"
                "     response_status = :status,"
                "     response_headers = CAST(:headers AS jsonb),"
                "     response_body = CAST(:body AS jsonb), request_id = :request_id"
                " WHERE tenant_id = :tenant_id AND user_id = :sub AND key = :key"
            ),
            {
                **self._key_params(caller, key),
                "status": outcome.status,
                "headers": json.dumps(outcome.headers),
                "body": json.dumps(outcome.body),
                "request_id": request_id,
            },
        )

    async def _release_key(self, caller: Caller, key: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM requests.idempotency_keys"
                    " WHERE tenant_id = :tenant_id AND user_id = :sub AND key = :key"
                    " AND status = 'IN_PROGRESS'"
                ),
                self._key_params(caller, key),
            )

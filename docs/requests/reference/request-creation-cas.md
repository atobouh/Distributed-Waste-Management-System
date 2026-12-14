# Request creation and CAS (Feature 30)

**Service:** `requests` · **Owner (IMP):** Atobouh Ariel, [@atobouh](https://github.com/atobouh) · **Status:** draft

## Purpose

Feature 30 lets an operator (`field_agent`, `supervisor` or `admin`) request the SPF for a waste location, safely under retries and concurrent clicks. Role names follow the class decision on [issue #197](https://github.com/sas-bergson/Distributed-Waste-Management-System/issues/197); if it renames them, this list and the API change with it. It also provides the compare-and-set (CAS) rule and the `ETag` / `If-Match` contract that every later state transition (Features 31, 33 and 34) reuses. The reasoning is in the [design notes](../design-notes.md).

## Where it fits

```mermaid
flowchart LR
    Client["Dashboard / field-agent app"] -->|Bearer JWT| Gateway
    Gateway --> RQ["requests :8003"]
    RQ -->|"GET /reports/{report_id}"| LOC["locations"]
    RQ -.->|JWKS| AUTH["auth"]
    RQ --> DB[("PostgreSQL, schema requests")]
    DB -->|outbox relay| Redis[("Redis: dwms.requests.events")]
```

| Talks to | Direction | Why |
|---|---|---|
| API Gateway | inbound | All client traffic; the gateway also rate-limits (`429`) |
| `locations` | outbound, HTTP | Checks that the location exists in the caller's tenant. Never reads its database. See [Location check](#location-check). |
| `auth` | outbound, cached | Fetches the JWKS to verify tokens (ADR-0001) |
| PostgreSQL | outbound | Owns the `requests` schema; no other service reads it |
| Redis | outbound, via the outbox | Publishes `request.created` and `request.state_changed` to `realtime` and `notifications` |

### Location check

Before storing a request, the service asks Locations whether the location exists. The contract was confirmed by the Locations owner in the review of PR #178:

- **Call:** `GET {LOCATIONS_SERVICE_URL}{LOCATIONS_LOOKUP_PATH}`, with `{report_id}` replaced by the request's `location_id`. The default path is `/reports/{report_id}`. The path is a setting, not code, because the class has not yet fixed the API prefix ([issue #293](https://github.com/sas-bergson/Distributed-Waste-Management-System/issues/293)); when it does, only the setting changes.
- **Token:** the caller's Bearer token is forwarded unchanged, so Locations applies the same tenant (district) rule as this service.
- **Answers and what they become:**

| Locations answers | Requests answers | Why |
|---|---|---|
| `200` | continues with the create | The location exists in the caller's tenant |
| `404` (also for a location in another district) | `404 LOCATION_NOT_FOUND`, stored under the idempotency key | The answer is final, so a retry replays it |
| `401` / `403` | `503 LOCATIONS_UNAVAILABLE`, key released | The token already passed this service's own check, so a refusal there is a problem between the services, not the caller's fault |
| `5xx`, timeout or no connection | `503 LOCATIONS_UNAVAILABLE`, key released | Nothing is stored; the same key works later |

## API

<swagger-ui src="../../api/requests.yaml"/>

What the specification cannot show:

- **Idempotency.** `X-Idempotency-Key` (16-64 characters, a ULID or UUID recommended) is optional. It is scoped to the caller's tenant and `sub` and kept for 24 hours. The same key and body replay the stored `201`, `404` or `409 ACTIVE_REQUEST_EXISTS`. The same key with a different body gives `422 IDEMPOTENCY_KEY_REUSED`. A concurrent call with the same key gives `409 IDEMPOTENCY_IN_PROGRESS`. Validation errors are not stored, so a corrected body can reuse the key.
- **Ordering of checks on create:** token (`401`), role (`403`), body (`422`), key, location (`404` / `503`), then the database (`409` if the location already has an active request).
- **Ordering of checks on a transition:** `If-Match` missing (`428`) or malformed (`422`); request not in the tenant (`404`); stale version (`409 REQUEST_STATE_CONFLICT`); action not allowed (`409 INVALID_TRANSITION`); then the CAS update, which can still miss under a race and answer `409`.
- **Versions.** Every response that carries a request also carries `ETag: "<version>"`. A client stores it and sends it back unchanged in `If-Match`. Only strong tags with a positive integer are accepted: `"3"` is valid; `W/"3"`, `*` and `"1", "2"` are not.
- **Listing (`GET /v1/api/requests`).** Requested by Feature 41 (SPF queue, [PR #304](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/304)) and owned by this service, because only it may read its database. Paging is keyset, not offset, so a request that changes between pages never makes another one be skipped or repeated. A cursor only works with the filters it was issued for. With `updated_since` the order switches to `updated_at`, so a client following changes cannot fall behind one that happens while it pages. Clients should subscribe to live events *before* loading the list, then apply the buffered events by `version`.
- **No automatic retry on `409`.** The client shows the `current` state and version from the error body and lets the operator decide again.
- **Transitions** are added by their features as `POST /v1/api/requests/{request_id}/{action}` with `If-Match`. They must call the shared helpers described below rather than writing their own update.

### Helpers for Features 31, 33 and 34

Module `services/requests/app/cas.py`:

| Helper | Use |
|---|---|
| `parse_if_match(header)` | Returns the expected version. Raises `428` / `422` errors. |
| `precheck(request_id, current, expected_version, to_state)` | Applies steps 3-4 of the ADR in order. Returns the `from_state` for the update. |
| `CAS_UPDATE_SQL` | The only allowed transition statement. Bind `to_state`, `from_state`, `expected_version`, `request_id`, `tenant_id`, `provider_id`, `reason`. |
| `cas_miss_error(request_id, current)` | Turns "0 rows updated" plus a re-read into `404` or `409` with `current`. |
| `format_etag(version)` | Renders the `ETag` header value. |

Module `services/requests/app/transitions.py` holds `RequestState`, `ACTIVE_STATES`, `TERMINAL_STATES` and the `ALLOWED_TRANSITIONS` table.

## Data model

Schema `requests`, owned by this service only. `location_id` and `requested_by` refer to data owned by other services and have no foreign keys. The full DDL is in ADR-0004. Feature 30 writes:

| Table | Feature 30 writes | Key constraint |
|---|---|---|
| `spf_requests` | One row per request, `state = 'REQUESTED'`, `version = 1` | Partial unique index on `(tenant_id, location_id)` for active states: at most one active request per location |
| `spf_request_transitions` | The creation audit row (`from_state` NULL, version 1) | `UNIQUE (request_id, version)` |
| `outbox_events` | One `request.created` event, in the same transaction | `UNIQUE (request_id, version)`, `event_id` unique |
| `idempotency_keys` | Reserved before the location check, completed with the stored response | Primary key `(tenant_id, user_id, key)`; expires after 24 hours |

```sql
-- The rule that makes duplicate active requests impossible, even for keyless clients.
CREATE UNIQUE INDEX spf_requests_one_active_per_location
    ON requests.spf_requests (tenant_id, location_id)
    WHERE state IN ('REQUESTED','ASSIGNED','IN_PROGRESS');
```

`request.created` event published on `dwms.requests.events`:

```json
{
  "event_id": "0b6c1f7e-2d3a-4f5b-9c8d-7e6f5a4b3c2d",
  "type": "request.created",
  "occurred_at": "2026-12-09T10:15:30Z",
  "tenant_id": "district-example-01",
  "request_id": "5b1f0c2e-8a4d-4c55-9d43-2f0e7d6b1a90",
  "location_id": "7f3a2c1e-4b5d-4e6f-8a9b-0c1d2e3f4a5b",
  "from_state": null,
  "to_state": "REQUESTED",
  "version": 1,
  "actor_id": "550e8400-e29b-41d4-a716-446655440000",
  "correlation_id": "01HVXL7Q2M3N4P5R6S7T8V9W0X"
}
```

## Configuration

The current slice is a library with no settings. The service will read the following variables (from ADR-0004) once its HTTP layer lands. Example values are fictional.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `REQUESTS_DATABASE_URL` | yes | none | PostgreSQL connection, e.g. `postgresql+asyncpg://dwms:<PASSWORD>@postgres:5432/dwms` |
| `LOCATIONS_SERVICE_URL` | yes | none | Locations API, e.g. `http://locations:8001` |
| `LOCATIONS_LOOKUP_PATH` | no | `/reports/{report_id}` | Path of the location check; `{report_id}` is replaced by `location_id`. Changes with the prefix decided in issue #293 |
| `LOCATIONS_TIMEOUT_SECONDS` | no | `2` | Location check timeout; beyond it the create answers `503` |
| `AUTH_JWKS_URL` | yes | none | Token verification keys, e.g. `http://gateway:8080/.well-known/jwks.json` |
| `AUTH_PUBLIC_KEY` | no | none | PEM fallback for development and tests only |
| `JWT_ISSUER` / `JWT_AUDIENCE` | no | `dwms-auth-service` / `dwms-microservices` | Required `iss` / `aud` |
| `IDEMPOTENCY_KEY_TTL_HOURS` | no | `24` | How long a key and its stored response are kept |
| `IDEMPOTENCY_LOCK_SECONDS` | no | `30` | How long an in-progress key blocks a concurrent call |
| `REDIS_URL` | yes | none | Event delivery, e.g. `redis://redis:6379/0` |

The service listens on port `8003`.

## Errors

All errors use the DWMS envelope `{ code, message, request_id }`, plus `existing_request_id` or `current` where noted.

| Code | HTTP status | When |
|---|---|---|
| `UNAUTHORIZED` | 401 | Token missing, expired or invalid |
| `FORBIDDEN` | 403 | Role not allowed, e.g. `citizen` |
| `REQUEST_NOT_FOUND` | 404 | No such request in the caller's tenant (also for other tenants' ids) |
| `LOCATION_NOT_FOUND` | 404 | The location does not exist in the caller's tenant |
| `ACTIVE_REQUEST_EXISTS` | 409 | The location already has an active request; see `existing_request_id` |
| `IDEMPOTENCY_IN_PROGRESS` | 409 | A call with the same key is still running |
| `REQUEST_STATE_CONFLICT` | 409 | `If-Match` is stale; see `current` |
| `INVALID_TRANSITION` | 409 | The action is not allowed from the current state |
| `VALIDATION_ERROR` | 422 | Invalid body, path id, key or `If-Match` |
| `IDEMPOTENCY_KEY_REUSED` | 422 | Same key, different body |
| `PRECONDITION_REQUIRED` | 428 | `If-Match` missing on a transition |
| `LOCATIONS_UNAVAILABLE` | 503 | Locations unreachable; nothing stored, key released |
| `SERVICE_UNAVAILABLE` | 503 | Database unreachable; nothing changed |

## Run and test locally

Before you start: Python 3.11 or later.

```bash
cd services/requests
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check . && ruff format --check .
mypy app tests
```

Expected result: all tests pass, and Ruff and mypy report no issues. Validate the contract and build these pages with:

```bash
pip install openapi-spec-validator && openapi-spec-validator docs/api/requests.yaml
pip install -r docs/requirements.txt && mkdocs build --strict
```

## Limits and known gaps

- **Not yet a running service.** The CAS and lifecycle rules are implemented and tested. The FastAPI endpoints, JWT verification, the idempotency store and the Alembic migration come next, together with integration tests against PostgreSQL. Until then, `pip install -e .` installs a library, not a server.
- **Open questions shared with other PRs:**
    - A request whose `X-Tenant-Id` header differs from the token: ADR-0004 says the header is ignored; the tenant-guard contract ([PR #264](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/264), rule G3) says `403 tenant_mismatch`.
    - Error-code casing: this service uses `UPPER_SNAKE`, the tenant guard `snake_case`.
    - The API prefix, `/v1/api` here versus `/api/v1` elsewhere ([issue #293](https://github.com/sas-bergson/Distributed-Waste-Management-System/issues/293)).

    This page will follow whatever those discussions decide.
- **Out of scope:** automatic creation from `LocationReported` events (see the [design notes](../design-notes.md#what-was-deliberately-left-out)).

## Related

- ADR-0004, SPF request service specification: [PR #167](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/167)
- ADR-0001, JWT authentication (shared with every service)
- Contract: `docs/api/requests.yaml` (embedded above)
- Implementation PR: [PR #178](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/178)
- Test suite (30/TEST): [PR #226](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/226)
- [Design notes](../design-notes.md) and the [service overview](../index.md)

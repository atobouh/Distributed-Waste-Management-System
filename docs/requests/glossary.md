# Glossary

Terms used in the SPF Request Service pages, the API and the code, in plain words. Each entry says where the idea appears.

## The domain

| Term | Meaning | Where |
|---|---|---|
| **SPF** | *Service provider* for waste collection: the company or municipal service whose trucks collect the waste. A request asks the SPF to send a truck. | Whole service |
| **SPF request** (request) | The decision to send the SPF to one waste location. It has a state, a version and a history. | `requests.spf_requests` table |
| **Waste location** | A place where waste was reported, owned by the Locations service. A request points to one by `location_id` (the `report_id` in Locations). | `location_id` field |
| **Operator** | A signed-in staff member who may create and handle requests: `field_agent`, `supervisor` or `admin` (names follow issue #197). | Roles in `docs/api/requests.yaml` |
| **Tenant** | A district. Every request belongs to one, and a user only ever sees their own district's requests. It comes only from the login token, never from the request body. | `tenant_id` column |
| **Dispatch** | Sending a truck. A request becomes `ASSIGNED` when a provider is chosen to go. | `ASSIGNED` state |
| **Double dispatch** | Two trucks sent to the same location for the same job. This is the main failure this service prevents. | [Design notes](design-notes.md) |

## Request states

| Term | Meaning |
|---|---|
| **State** | Where a request is in its life. There are six. |
| **Active state** | `REQUESTED`, `ASSIGNED` or `IN_PROGRESS`: the job is still open. A location can have at most **one** active request. |
| **Terminal state** | `COLLECTED`, `REJECTED` or `CANCELLED`: the job is over. A terminal request never changes again. |
| **Transition** | A move from one state to another, such as `REQUESTED → ASSIGNED`. Only the moves in `app/transitions.py` are allowed, and there are no backward moves. |

## Consistency (keeping data correct when things happen at once)

| Term | Meaning | Where |
|---|---|---|
| **Concurrency** | Two or more actions on the same data at the same moment, e.g. two supervisors pressing *Assign* together. | Race tests in `tests/integration/test_transition.py` |
| **Race condition** | A bug where the result depends on which concurrent action happens to run first. | Same |
| **Version** | A counter on each request: `1` when created, `+1` on every change. It tells a client whether its copy is still current. | `version` column |
| **CAS (Compare-And-Set)** | Change a row **only if it still has the values you read**. One SQL statement, `UPDATE … WHERE id = ? AND state = ? AND version = ?`, checks and changes together, so nobody can slip in between. If 0 rows change, someone else got there first and the caller gets `409`. | `app/cas.py`, `CAS_UPDATE_SQL` |
| **Optimistic concurrency** | The approach CAS belongs to: don't lock while the user thinks; check at the moment of writing instead. | Same |
| **ETag** | A response header carrying the request's version, e.g. `ETag: "3"`. | Every response with a request |
| **If-Match** | A request header in which the client sends the `ETag` back on a change, meaning "only do this if the request is still at version 3". Missing → `428`; outdated → `409`. | Transition endpoints |
| **Idempotent / idempotency** | Doing something twice has the same effect as doing it once. | — |
| **Idempotency key** | A unique value the client sends with a create (`X-Idempotency-Key`). If the same create is retried with the same key, the stored answer is returned instead of creating a second request. Kept 24 hours, per user and tenant. | `app/store.py`, `idempotency_keys` table |
| **Retry** | A client sending the same call again, usually after a timeout, without knowing whether the first one worked. Idempotency keys make retries safe. | — |
| **Partial unique index** | A database rule that is unique only for some rows. Here: one request per location **among active states only**, so a location can get a new request once the old one is finished. | `spf_requests_one_active_per_location` in migration 0001 |
| **Transaction** | A group of database writes that all happen or none do. A state change, its audit row and its event are saved in one transaction. | `RequestStore.create`, `transition` |

## Events and history

| Term | Meaning | Where |
|---|---|---|
| **Audit row** | A permanent record of each change: who (`actor_id`), when, from which state to which, and the version after it. Creation is recorded too. | `spf_request_transitions` table |
| **Event** | A message telling other services that something happened: `request.created` or `request.state_changed`. | `outbox_events` table |
| **Transactional outbox** | Saving the event in the **same transaction** as the change, then publishing it afterwards. A change is never saved without its event, or the reverse. | `outbox_events` table |
| **At-least-once delivery** | An event may arrive more than once, never zero times. Consumers drop duplicates by `event_id` and order events by `version`. | `realtime`, `notifications` |

## Architecture and tools

| Term | Meaning |
|---|---|
| **ADR (Architecture Decision Record)** | A short document recording one design decision: the context, the decision, the alternatives and the consequences. Once accepted, everyone follows it. |
| **ADR-0004** | The class decision on how SPF requests are created and how their states change with CAS (PR #167). This service implements it. |
| **ADR-0001** | The class decision on login tokens: JWT signed with RS256, checked with the auth service's public keys (JWKS). |
| **JWT** | *JSON Web Token*: the signed login token sent as `Authorization: Bearer …`. It carries the user (`sub`), the tenant and the role. |
| **Migration** | A versioned script that creates or changes database tables. We use **Alembic**: `0001` creates the schema, `0002` adds an index for the list operation. |
| **Keyset paging** | Loading a long list page by page using the last item seen (`created_at`, `id`) instead of a page number. A request that changes between pages is never skipped or shown twice. |
| **Cursor** | The opaque token that marks where the next page starts. It only works with the filters it was issued for. |
| **CAP: consistency over availability** | When the database cannot be reached, this service answers `503` rather than guessing, because a wrong answer can dispatch a truck. |
| **Integration test** | A test that runs against a real PostgreSQL database rather than a fake, so the database rules themselves are tested. |

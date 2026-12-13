# Design notes: one site, one truck

These notes record the reasoning behind the Requests service: the risks it must handle, the options considered, and why each choice was made. The binding decision is ADR-0004 by Nkengbeza Clinton ([PR #167](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/167)). This page is the implementer's view of it (Feature 30, Atobouh Ariel): how the rules translate into code and tests, and which failure each rule exists for.

## The problem

An SPF request sends a paid collection truck to a waste location. Two outcomes are unacceptable:

1. **Double dispatch:** two trucks for one site, because two operators acted at once or a client retried.
2. **Lost decision:** an operator's change silently overwritten by another's, so the history no longer says who decided what.

Everything else (a slow screen, a clear error, a retry) is acceptable. This ordering of harms is the basis for every choice below.

## What can go wrong, and the answer to each

| # | Situation | Without a rule | Rule | Response |
|---|---|---|---|---|
| 1 | Two supervisors press **Assign** on the same request at the same moment | Both succeed: two trucks | Compare-and-set on `version` | One `200`, one `409 REQUEST_STATE_CONFLICT` with the current state |
| 2 | The network drops the `201` and the app retries the create | Two requests for one site | `X-Idempotency-Key` | The retry receives the stored `201` |
| 3 | A script without a key retries, or two agents report the same site | Two active requests | One active request per location (unique index) | `409 ACTIVE_REQUEST_EXISTS` with `existing_request_id` |
| 4 | A client acts on a screen read an hour ago | It overwrites a newer decision | `If-Match` is mandatory | `428` if missing, `409` with `current` if stale |
| 5 | The Locations service is down | A request for a location that may not exist | Check the location first, store nothing on failure | `503 LOCATIONS_UNAVAILABLE`; the same key works later |
| 6 | The database primary is unreachable | Guessing, or writing to a stale copy | Refuse | `503 SERVICE_UNAVAILABLE`; nothing changed |
| 7 | A user tries request ids from another district | Data leaks across tenants | Tenant from the verified token only | `404`, as if the id did not exist |

Rows 1 to 4 are about concurrency, row 5 is about dependencies, row 6 is about partitions and row 7 is about isolation. The sections below take them in that order.

## Decision 1: compare-and-set, not locks

Every state change is **one** SQL statement whose `WHERE` clause holds the whole condition:

```sql
UPDATE requests.spf_requests
   SET state = :to_state, version = version + 1, updated_at = now()  -- plus provider_id / reason
 WHERE id = :request_id
   AND tenant_id = :tenant_id
   AND state = :from_state
   AND version = :expected_version
RETURNING *;
```

PostgreSQL applies conflicting updates to a row one after the other. The first one changes `version`, so the second no longer matches its `WHERE` clause and updates **zero rows**. There is no window between checking and writing, because the check is part of the write.

```mermaid
sequenceDiagram
    autonumber
    participant A as Supervisor A
    participant B as Supervisor B
    participant RQ as requests
    participant DB as PostgreSQL
    A->>RQ: GET request: ETag "1"
    B->>RQ: GET request: ETag "1"
    A->>RQ: assign, If-Match "1"
    RQ->>DB: UPDATE ... WHERE version = 1
    DB-->>RQ: 1 row, now version 2
    RQ-->>A: 200, ETag "2"
    B->>RQ: assign, If-Match "1"
    RQ->>DB: UPDATE ... WHERE version = 1
    DB-->>RQ: 0 rows
    RQ-->>B: 409 REQUEST_STATE_CONFLICT (ASSIGNED, version 2)
```

| Option | Why not |
|---|---|
| `SELECT ... FOR UPDATE`, then `UPDATE` | The lock is held across round trips. Contention means waiting on timeouts instead of an immediate answer, and a crashed replica holds the lock until its connection dies. |
| A distributed lock in Redis | It puts a second system on the critical path, and a lease that expires mid-request lets two writers both succeed. |
| Last write wins, reconcile later | Both trucks have left before reconciliation runs. |
| `SERIALIZABLE` isolation everywhere | It also aborts transactions that do not conflict, and every write then needs a retry loop. |

**In code:** `CAS_UPDATE_SQL` in `services/requests/app/cas.py` is the ADR's statement, verbatim. A test checks that the `id`, `tenant_id`, `state` and `version` conditions are all in that single statement, so nobody can "simplify" it into a read followed by a write.

### Errors that help the operator

The losing operator receives `409` with the request's **current** state and version, so the dashboard can redraw the request in place and let the operator decide again. A client never retries a `409` on its own. It cannot tell whether the change it sees was its own lost success or someone else's decision, and guessing would bring back exactly the double-dispatch risk.

Before the `UPDATE`, `precheck()` reads the row so the error is precise, in the ADR's order:

1. Not in the caller's tenant → `404`.
2. Version differs from `If-Match` → `409 REQUEST_STATE_CONFLICT`. This is checked **before** the action, so a client that read version 1 and tries `assign` after someone cancelled learns that the request *changed*, not only that `assign` is now invalid.
3. Action not allowed from the current state → `409 INVALID_TRANSITION`.

This read is only for messages. The guarantee remains the `WHERE` clause, which still protects against a writer that slips in between the read and the update.

## Decision 2: two layers against duplicate creation

```mermaid
sequenceDiagram
    autonumber
    participant C as Field-agent app
    participant RQ as requests
    participant DB as PostgreSQL
    C->>RQ: POST /requests, X-Idempotency-Key K
    RQ->>DB: reserve K, create request
    DB-->>RQ: committed
    RQ--xC: 201 lost on a weak network
    C->>RQ: same POST, same key K
    RQ->>DB: K is COMPLETED
    RQ-->>C: the stored 201 (same id, same ETag)
```

Two mechanisms work together, because each one alone has a blind spot:

- **The idempotency key** tells a *retry* apart from a *new intention*. The same key and body replay the stored answer; the same key with a different body is rejected (`422 IDEMPOTENCY_KEY_REUSED`) rather than guessed at. Keys are scoped to the tenant and user, and kept for 24 hours.
- **The partial unique index** `(tenant_id, location_id) WHERE state IN (active states)` protects even clients that send no key, and two different agents reporting the same site. The database, not application code, refuses the second active request.

The key is optional (ADR-0004, alternative 7). Requiring it would burden simple clients and scripts, while the index already prevents the dangerous outcome. Keyless clients get a clear `409` with the existing id instead of a silent duplicate.

## Decision 3: consistency over availability

During a network partition a distributed system must choose between answering (availability) and answering correctly (consistency). DWMS makes this choice **per service**:

```mermaid
flowchart LR
    subgraph AP["May lag, must answer"]
        MAP["Map tiles"]
        DASH["Dashboards"]
        NOTE["Notifications"]
    end
    subgraph CP["Must be right, may refuse"]
        REQ["SPF requests"]
    end
    REQ -->|"events, at least once"| AP
```

The map can show a location's state from a second ago and correct itself. A dispatch decision cannot be corrected once the truck has left. So Requests writes only to the primary database and answers `503 SERVICE_UNAVAILABLE` when it cannot reach it. A replica read may return an old `ETag`, but the next transition then fails safely with `409`, so stale reads never become wrong writes.

Other services learn about changes through events written to an **outbox table** in the same transaction as the change, then published to Redis by a relay. The event cannot be lost if the service crashes after committing, and it cannot announce a change that was rolled back. Delivery is at least once, so consumers de-duplicate by `event_id` and order by `version`.

## Decision 4: the tenant comes only from the token

The service verifies the JWT itself, following ADR-0001 (zero trust: a request that reached the service is not trusted just because it passed the gateway). `tenant_id` and `sub` come only from the verified token. Every query, including the CAS `WHERE` clause, filters by that tenant. A request in another tenant answers `404`, never `403`, so the response does not reveal that the id exists.

## What was deliberately left out

- **Automatic creation from `LocationReported` events.** A citizen report or a sensor event does not create a request. Creating one dispatches a paid truck, and events are delivered at least once, so noisy or duplicated events would become real dispatches. Requests are created only by an authenticated operator (`field_agent`, `supervisor` or `admin`). If the class wants that link, it needs its own ADR with an event-derived idempotency key and the same one-active-request rule.
- **Mandatory idempotency keys**, for the reason given in decision 2.
- **Backward transitions.** A terminal request stays terminal. A new need for collection is a new request with its own history.

## How we know it holds

Each rule maps to tests. *Unit* tests run anywhere. *Integration* tests run against a real PostgreSQL built by the real migration (see the [reference](reference/request-creation-cas.md#run-and-test-locally)); they are skipped when no test database is configured.

| Rule | Test | Level |
|---|---|---|
| Lifecycle table matches ADR-0004, for all 36 state pairs | `tests/test_transitions.py` | unit |
| This documentation's lifecycle diagram matches the code | `tests/test_docs_lifecycle.py` | unit |
| The CAS statement guards id, tenant, state and version together | `tests/test_cas.py` | unit |
| `If-Match`: missing → 428, malformed → 422, stale → 409 before the action | `tests/test_cas.py` | unit |
| 20 concurrent `assign` calls with one `If-Match`: exactly one wins, one audit row and one event for version 2 | `tests/integration/test_transition.py` | integration |
| The `WHERE` clause holds even after the precheck passed (a held row lock makes the race deterministic) | `tests/integration/test_transition.py` | integration |
| 20 agents create for one site at once: one request, 19 × `409` naming it | `tests/integration/test_create.py` | integration |
| Same key twice: one request; same key, other body: `422`; keyless retry: `409` with the first id | `tests/integration/test_create.py` | integration |
| Locations down: nothing stored, key released, same key succeeds later | `tests/integration/test_create.py` | integration |
| A failed event insert rolls the state change back | `tests/integration/test_transition.py` | integration |
| Another tenant's id → `404`, nothing changed | `tests/integration/test_transition.py` | integration |
| Database down → `503` | `tests/integration/test_create.py` | integration |
| Listing: a request leaving the filter between pages makes no other request be skipped (keyset, not offset) | `tests/integration/test_list.py` | integration |
| Listing with `updated_since`: a request changed on an earlier page comes back with its new version | `tests/integration/test_list.py` | integration |
| Listing: only the caller's tenant; a cursor only works with its own filters and cannot reach another tenant | `tests/integration/test_list.py` | integration |
| `citizen` → `403` | — | HTTP layer (next), and the 30/TEST suite ([PR #226](https://github.com/sas-bergson/Distributed-Waste-Management-System/pull/226)) |

To check that the race tests test something, remove `AND version = :expected_version` from `CAS_UPDATE_SQL` and run them: both fail, because several operators then "win".

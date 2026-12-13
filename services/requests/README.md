# SPF Request Service (`services/requests`)

Objective 3, Group 6. Owns SPF collection requests and their lifecycle.

- **Contract:** [`docs/api/requests.yaml`](../../docs/api/requests.yaml) (OpenAPI 3.1)
- **Docs:** [overview](../../docs/requests/index.md), [design notes](../../docs/requests/design-notes.md) (why it works this way), [Feature 30 reference](../../docs/requests/reference/request-creation-cas.md)
- **Design:** ADR-0004, SPF request service specification (PR #167)
- **Auth:** ADR-0001, the service verifies the Bearer JWT itself; `tenant_id` comes only from the token

## Scope

Requests are created only by an authenticated operator (`field_agent`, `supervisor` or `admin`) through `POST /v1/api/requests`. **Automatic creation from `LocationReported` events is out of scope** for Feature 30 and is not planned by ADR-0004: each request dispatches a paid truck, and events are delivered at least once, so noisy or duplicated events would become real dispatches. That link would need its own ADR (an event-derived idempotency key plus the one-active-request rule).

## Status (Feature 30, 30/IMP)

| Part | State |
|------|-------|
| OpenAPI spec for create / read / health, aligned with final ADR-0004 | done |
| Transition table (`app/transitions.py`) | done |
| CAS helpers: ADR statement, `If-Match` parsing, ordered precheck, CAS-miss mapping (`app/cas.py`) | done |
| Docs: overview, design notes, Feature 30 reference; test keeping the lifecycle diagram in sync | done |
| Schema + Alembic migration (`migrations/`), exactly as ADR-0004 specifies | done |
| Store (`app/store.py`): idempotent create, one active request per location, CAS transition with audit row and outbox event in one transaction | done |
| List (`GET /v1/api/requests`) for the SPF queue (Feature 41, #304): keyset paging, filters bound to the cursor, `updated_since` ordered by `updated_at` (migration `0002`) | done |
| Integration tests against PostgreSQL: 20 concurrent assigns have one winner, 20 concurrent creates give one request, retries, atomicity, tenant isolation | done |
| FastAPI endpoints, JWT verification and roles, Locations HTTP client, outbox relay | next |
| Dockerfile, `/healthz`, Compose service block | next |

## Run the checks

```bash
cd services/requests
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check . && ruff format --check .
mypy app tests migrations
```

The integration tests need a disposable PostgreSQL; without `REQUESTS_TEST_DATABASE_URL` they are skipped. See [Run and test locally](../../docs/requests/reference/request-creation-cas.md#run-and-test-locally).

# SPF Request Service

The SPF Request Service (`services/requests`, Group 6, Objective 3) owns the **SPF request**: the formal decision to send the waste-collection service provider (SPF) to one waste location. It is the single source of truth for a request's state, version and history.

A request dispatches a real, paid truck. Showing a waste location one second late on the map is harmless; dispatching two trucks to it, or none, is not. That single fact shapes every design choice in this service.

## Where it fits

```mermaid
flowchart LR
    OP["Operator<br/>(field agent, supervisor)"] -->|HTTPS + Bearer JWT| GW["API Gateway"]
    GW --> RQ["requests<br/>(this service)"]
    RQ -->|"does the location exist?"| LOC["locations"]
    RQ -.->|"verification keys (JWKS)"| AUTH["auth"]
    RQ --> DB[("PostgreSQL<br/>schema requests")]
    DB -->|"outbox relay"| RD["Redis<br/>dwms.requests.events"]
    RD --> RT["realtime<br/>(live map)"]
    RD --> NT["notifications"]
```

Most of DWMS can tolerate stale reads: map tiles, dashboards and notifications may lag by a second and catch up. Requests cannot, so it is deliberately the **consistent** part of the system. When its database is unreachable it answers `503` and changes nothing, rather than guessing. The [design notes](design-notes.md) explain this trade-off and the alternatives that were rejected.

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> REQUESTED : create (Feature 30)
    REQUESTED --> ASSIGNED : assign (31)
    REQUESTED --> REJECTED : reject (34)
    REQUESTED --> CANCELLED : cancel (34)
    ASSIGNED --> IN_PROGRESS : start (33)
    ASSIGNED --> REJECTED : reject (34)
    ASSIGNED --> CANCELLED : cancel (34)
    IN_PROGRESS --> COLLECTED : collect (33)
    IN_PROGRESS --> CANCELLED : cancel (34)
    COLLECTED --> [*]
    REJECTED --> [*]
    CANCELLED --> [*]
```

`REQUESTED`, `ASSIGNED` and `IN_PROGRESS` are active: a location has at most one active request at a time. The three other states are terminal, and there are no backward transitions. The table in `services/requests/app/transitions.py` is the code version of this diagram, and a unit test fails if the two ever disagree.

## Features and pages

| Feature | What it adds | Page |
|---|---|---|
| 30 | Request creation and the compare-and-set (CAS) rule every transition uses | [Request creation and CAS](reference/request-creation-cas.md) |
| 30 (for 41) | Listing a tenant's requests, used by the SPF queue | [Request creation and CAS](reference/request-creation-cas.md#api) |
| 31 | `assign` (provider selection) | Added by Feature 31 |
| 33 | `start`, `collect` | Added by Feature 33 |
| 34 | `cancel`, `reject` | Added by Feature 34 |

New to the terms (CAS, idempotency key, ADR, tenant, outbox)? Read the [glossary](glossary.md) first.

Start with the [design notes](design-notes.md) for *why* the service works this way, and with the [Feature 30 reference](reference/request-creation-cas.md) for *what* it exposes.

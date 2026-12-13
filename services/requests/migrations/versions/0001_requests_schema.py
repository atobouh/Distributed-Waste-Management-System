"""Create the requests schema exactly as ADR-0004 "Data Model" specifies.

The statements below are copied verbatim from ADR-0004 (PR #167). Keep them
identical: tests/integration/test_migration.py checks the resulting tables,
indexes and constraints. The schema itself is created by migrations/env.py,
before Alembic's version table, so both live in `requests`.

Revision ID: 0001
Revises:
Create Date: 2026-12-13
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE_SQL = """
-- One row per SPF request.
CREATE TABLE requests.spf_requests (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     text        NOT NULL,                       -- from the token
    location_id   uuid        NOT NULL,                       -- owned by the locations service
    state         text        NOT NULL DEFAULT 'REQUESTED'
                  CHECK (state IN ('REQUESTED','ASSIGNED','IN_PROGRESS','COLLECTED','REJECTED','CANCELLED')),
    priority      text        NOT NULL DEFAULT 'NORMAL' CHECK (priority IN ('LOW','NORMAL','HIGH')),
    notes         text        CHECK (char_length(notes) <= 1000),
    requested_by  text        NOT NULL,                       -- creator's sub
    provider_id   uuid,                                       -- set by Feature 31
    reason        text,                                       -- set by Feature 34
    version       integer     NOT NULL DEFAULT 1 CHECK (version >= 1),  -- CAS version
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- Rule 2: at most one active request per location within a tenant.
CREATE UNIQUE INDEX spf_requests_one_active_per_location
    ON requests.spf_requests (tenant_id, location_id)
    WHERE state IN ('REQUESTED','ASSIGNED','IN_PROGRESS');

-- Dashboard queue: a tenant's requests by state, newest first.
CREATE INDEX spf_requests_tenant_state_created
    ON requests.spf_requests (tenant_id, state, created_at DESC);

-- Audit trail: one insert-only row per state change, including creation.
CREATE TABLE requests.spf_request_transitions (
    id              bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id      uuid        NOT NULL REFERENCES requests.spf_requests (id) ON DELETE RESTRICT,
    tenant_id       text        NOT NULL,
    from_state      text        CHECK (from_state IN ('REQUESTED','ASSIGNED','IN_PROGRESS','COLLECTED','REJECTED','CANCELLED')),  -- NULL for creation
    to_state        text        NOT NULL CHECK (to_state IN ('REQUESTED','ASSIGNED','IN_PROGRESS','COLLECTED','REJECTED','CANCELLED')),
    version         integer     NOT NULL CHECK (version >= 1),  -- request version after the change
    actor_id        text        NOT NULL,                     -- caller's sub
    correlation_id  text        NOT NULL,                     -- X-Request-Id
    reason          text,
    occurred_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (request_id, version)
);

-- Events waiting to be (or already) published by the outbox relay.
CREATE TABLE requests.outbox_events (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,  -- publishing order
    event_id      uuid        NOT NULL UNIQUE,                -- same value as payload.event_id
    type          text        NOT NULL CHECK (type IN ('request.created','request.state_changed')),
    tenant_id     text        NOT NULL,
    request_id    uuid        NOT NULL REFERENCES requests.spf_requests (id) ON DELETE RESTRICT,
    version       integer     NOT NULL CHECK (version >= 1),
    payload       jsonb       NOT NULL,                       -- the event exactly as published
    created_at    timestamptz NOT NULL DEFAULT now(),
    available_at  timestamptz NOT NULL DEFAULT now(),         -- next attempt not before
    published_at  timestamptz,                                -- NULL until Redis accepted it
    attempts      integer     NOT NULL DEFAULT 0,
    last_error    text,
    UNIQUE (request_id, version)
);

CREATE INDEX outbox_events_unpublished
    ON requests.outbox_events (available_at, id)
    WHERE published_at IS NULL;

-- Stored outcomes of creates sent with X-Idempotency-Key.
CREATE TABLE requests.idempotency_keys (
    tenant_id         text        NOT NULL,
    user_id           text        NOT NULL,                   -- caller's sub
    key               text        NOT NULL CHECK (char_length(key) BETWEEN 16 AND 64),
    request_hash      char(64)    NOT NULL,                   -- SHA-256 hex of the canonical body
    status            text        NOT NULL CHECK (status IN ('IN_PROGRESS','COMPLETED')),
    locked_until      timestamptz,                            -- while IN_PROGRESS
    response_status   smallint,                               -- stored response, when COMPLETED
    response_headers  jsonb,
    response_body     jsonb,
    request_id        uuid        REFERENCES requests.spf_requests (id) ON DELETE SET NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    expires_at        timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, user_id, key)
);

CREATE INDEX idempotency_keys_expires_at ON requests.idempotency_keys (expires_at);
"""

DOWNGRADE_SQL = """
DROP TABLE requests.idempotency_keys;
DROP TABLE requests.outbox_events;
DROP TABLE requests.spf_request_transitions;
DROP TABLE requests.spf_requests;
"""


def _statements(sql: str) -> list[str]:
    """Split on ';' at line ends: asyncpg runs one statement per call."""
    return [stmt.strip() for stmt in sql.split(";\n") if stmt.strip().strip(";")]


def upgrade() -> None:
    for stmt in _statements(UPGRADE_SQL):
        op.execute(stmt)


def downgrade() -> None:
    for stmt in _statements(DOWNGRADE_SQL):
        op.execute(stmt)

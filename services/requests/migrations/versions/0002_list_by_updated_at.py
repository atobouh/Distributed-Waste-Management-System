"""Index for listing a tenant's requests by updated_at (GET /v1/api/requests).

Feature 41 (SPF queue, sas-bergson#304) follows changes with `updated_since`, which
pages by (updated_at, id). Without this index that query scans every request of
the tenant. Additive only: ADR-0004's tables are unchanged.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-13
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX spf_requests_tenant_updated"
        " ON requests.spf_requests (tenant_id, updated_at, id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX requests.spf_requests_tenant_updated")

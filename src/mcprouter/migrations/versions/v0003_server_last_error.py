"""Last discovery failure on ``mcp_servers`` (why a server is offline).

Three nullable columns; no backfill, no data movement. The sync write path
(``discovery.sync.DiscoveryService``) fills them from the curated
``ConnectorError.kind`` / ``.message`` and clears them on the next successful
sync. Expand-only: old code ignores the columns, so a mixed-version rollout
is safe; the downgrade only drops what this revision added.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision: str | None = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mcp_servers", sa.Column("last_error_kind", sa.String(20), nullable=True))
    op.add_column("mcp_servers", sa.Column("last_error_message", sa.Text(), nullable=True))
    op.add_column(
        "mcp_servers", sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("mcp_servers", "last_error_at")
    op.drop_column("mcp_servers", "last_error_message")
    op.drop_column("mcp_servers", "last_error_kind")

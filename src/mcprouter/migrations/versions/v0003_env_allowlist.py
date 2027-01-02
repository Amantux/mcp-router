"""Per-server stdio child-env allowlist (idea 100).

``mcp_servers.env_allowlist`` is a JSON list of exact router variable NAMES a
stdio server may receive in addition to the minimal base env. Non-secret and
off by default. Existing rows are backfilled to ``[]`` so the column can be
NOT NULL without a server default (the model declares none).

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
    op.add_column("mcp_servers", sa.Column("env_allowlist", sa.JSON(), nullable=True))
    op.execute("UPDATE mcp_servers SET env_allowlist = '[]'::json WHERE env_allowlist IS NULL")
    op.alter_column("mcp_servers", "env_allowlist", nullable=False)


def downgrade() -> None:
    op.drop_column("mcp_servers", "env_allowlist")

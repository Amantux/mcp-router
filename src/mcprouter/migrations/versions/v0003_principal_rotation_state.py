"""Principal key-rotation state (idea 341, A4-006).

Three additive NULLABLE columns on `agent_principals`; no server defaults, no
backfill and no row rewrite, so the upgrade is metadata-only on Postgres and a
rollback to the previous image keeps working (old ORM code ignores columns it
does not know, and nothing here is required to read a row).

* `rotated_at` — set by `POST /api/v1/principals/{id}/rotate-key`. The ONE
  authority marker: `auth.principals.bootstrap_principals` never overwrites the
  key_hash of a row that has it, so an API rotation outlives a restart with a
  stale `MCPR_AGENT_KEYS` entry.
* `last_used_at` — best-effort last successful authentication.
* `managed_by` — which writer last owned the key: 'env' | 'api'.

Rows created before this revision stay NULL on all three (unknown ownership,
never rotated), which is exactly the env-wins behaviour they had before.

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

# Ordered: `upgrade` adds them in this order, `downgrade` drops them reversed.
# (Unannotated on purpose: the element types differ, and a declared
# `TypeEngine[object]` would be an invariance error under mypy strict.)
COLUMNS = (
    ("rotated_at", sa.DateTime(timezone=True)),
    ("last_used_at", sa.DateTime(timezone=True)),
    ("managed_by", sa.String(length=8)),
)


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("agent_principals", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _type in reversed(COLUMNS):
        op.drop_column("agent_principals", name)

"""Encrypt existing credential rows at rest (secrets_at_rest envelope).

Revision 0003 rewraps every `mcp_server_credentials.env` row into the
`env:1:<kid>:<fernet>` envelope of `mcprouter.secrets_at_rest` when
MCPR_SECRETS_KEY is configured. Rows whose every value already carries the
current key id are skipped, so the upgrade is idempotent (a second run
rewrites nothing) and resumable: each batch commits on its own, so a failure
(e.g. an envelope encrypted under a key id the ring does not know) leaves the
batches before it committed, and the re-run skips those and carries on.

`downgrade()` is the exact inverse: it decrypts the rows back to plaintext
with the same key ring (plaintext values pass through untouched), so an
alembic rollback stays possible. Without a configured key both directions log
a single line and touch no row: values stay exactly as they are.

The column type, the table and `mcprouter.models` are untouched — the codec
only rewraps values inside the existing JSON column. Log lines carry counts
only: never a value, a token or a key.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:  # the runtime import is local to _codec(): keep alembic env loading cheap
    from mcprouter.secrets_at_rest import Codec

revision = "0003"
down_revision: str | None = "0002"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)

# Rows per transaction. A batch that fails (an unknown key id, a tampered
# token) leaves the earlier batches committed; the re-run skips the rows that
# are already wrapped, so the migration resumes instead of starting over.
BATCH_SIZE = 100

_NO_KEY_UPGRADE = "MCPR_SECRETS_KEY not set: credential rows left in plaintext"
_NO_KEY_DOWNGRADE = "MCPR_SECRETS_KEY not set: credential rows left as-is"

# Core view of the table with the baseline's own column types (String PK,
# JSON env): the codec rewraps the values, nothing is hand-cast.
_CREDENTIALS = sa.table(
    "mcp_server_credentials",
    sa.column("server_id", sa.String(length=36)),
    sa.column("env", sa.JSON()),
)


def _codec() -> Codec:
    """The at-rest codec from the process environment. Both imports happen
    here so that alembic's env loading stays cheap."""
    from mcprouter.secrets_at_rest import Codec
    from mcprouter.settings import Settings

    return Codec.from_settings(Settings.from_env())


def _batches(bind: sa.Connection) -> Iterator[list[tuple[str, dict[str, str]]]]:
    """Keyset-paginated ``(server_id, env)`` batches. ``server_id`` is the
    primary key and never changes here, so the walk is stable across the
    per-batch commits."""
    after = ""
    while True:
        rows = bind.execute(
            sa.select(_CREDENTIALS.c.server_id, _CREDENTIALS.c.env)
            .where(_CREDENTIALS.c.server_id > after)
            .order_by(_CREDENTIALS.c.server_id)
            .limit(BATCH_SIZE)
        ).all()
        if not rows:
            return
        yield [(row.server_id, row.env) for row in rows]
        after = rows[-1].server_id


def _rewrap(
    bind: sa.Connection,
    transform: Callable[[dict[str, str]], dict[str, str] | None],
) -> tuple[int, int]:
    """Apply ``transform`` to every row, in batches. A row the transform
    returns ``None`` for is skipped (left untouched); the rest are updated
    one statement per row. Each batch commits on its own."""
    wrapped = 0
    skipped = 0
    for rows in _batches(bind):
        updates: list[tuple[str, dict[str, str]]] = []
        for server_id, env in rows:
            target = transform(env)
            if target is None:
                skipped += 1
            else:
                updates.append((server_id, target))
        for server_id, target in updates:
            bind.execute(
                sa.update(_CREDENTIALS)
                .where(_CREDENTIALS.c.server_id == server_id)
                .values(env=target)
            )
        wrapped += len(updates)
        bind.commit()  # resumable: the next batch (or re-run) starts fresh
    return wrapped, skipped


def _wrap(codec: Codec) -> Callable[[dict[str, str]], dict[str, str] | None]:
    """Encrypt every value; ``None`` when the row already carries only the
    current key's envelopes (the idempotent skip)."""

    def transform(env: dict[str, str]) -> dict[str, str] | None:
        if not codec.needs_reencrypt(env):
            return None
        # Decrypt first: an envelope under an older (but known) key is
        # re-wrapped under the current key, never double-wrapped.
        return codec.encrypt_env(codec.decrypt_env(env))

    return transform


def _unwrap(codec: Codec) -> Callable[[dict[str, str]], dict[str, str] | None]:
    """Decrypt every envelope value (plaintext passes through); ``None`` when
    the row is already plaintext (the idempotent skip)."""

    def transform(env: dict[str, str]) -> dict[str, str] | None:
        plain = codec.decrypt_env(env)
        return plain if plain != env else None

    return transform


def upgrade() -> None:
    codec = _codec()
    if codec.at_rest != "encrypted":
        log.info(_NO_KEY_UPGRADE)
        return
    wrapped, skipped = _rewrap(op.get_bind(), _wrap(codec))
    log.info("credential env: %d row(s) re-wrapped, %d skipped", wrapped, skipped)


def downgrade() -> None:
    codec = _codec()
    if codec.at_rest != "encrypted":
        log.info(_NO_KEY_DOWNGRADE)
        return
    wrapped, skipped = _rewrap(op.get_bind(), _unwrap(codec))
    log.info("credential env: %d row(s) decrypted to plaintext, %d skipped", wrapped, skipped)

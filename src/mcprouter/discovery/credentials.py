"""Server-side credential storage for stdio servers (FR-07).

The table itself (`ServerCredentialRecord`, `mcp_server_credentials`) lives in
`mcprouter.models` (adopted at integration); this module keeps the access
helpers. Values are credentials: never logged, never returned by the API
(only the variable NAMES are exposed).

This module is the ONLY read/write path for `ServerCredentialRecord.env`:
`registry.register_server` funnels every write through `set_env` and
`registry.target_for` funnels every connector through `get_env`. With
MCPR_SECRETS_KEY configured, values are stored in the ``env:1:<kid>:<token>``
envelope of `mcprouter.secrets_at_rest` and decrypted on read; in an unkeyed
deployment (and for legacy plaintext rows) values are read as-is, and a legacy
row is rewritten encrypted by its next `set_env` (lazy upgrade). The codec is
the process-wide one from `mcprouter.secrets_at_rest.configured()` — never
read the environment or import `mcprouter.settings` here.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from mcprouter.models import ServerCredentialRecord
from mcprouter.secrets_at_rest import configured

__all__ = ["ServerCredentialRecord", "env_names", "get_env", "set_env"]


def get_env(session: Session, server_id: str) -> dict[str, str]:
    rec = session.get(ServerCredentialRecord, server_id)
    return dict(configured().decrypt_env(rec.env)) if rec else {}


def env_names(session: Session, server_ids: list[str]) -> dict[str, list[str]]:
    """Variable NAMES per server (safe to expose) — one query for many servers.

    Reads the dict keys only, so it works unchanged on encrypted values.
    """
    if not server_ids:
        return {}
    rows = session.scalars(
        select(ServerCredentialRecord).where(ServerCredentialRecord.server_id.in_(server_ids))
    )
    return {r.server_id: sorted(r.env) for r in rows}


def set_env(session: Session, server_id: str, env: dict[str, str]) -> None:
    """Store ``env`` encrypted under the configured codec (identity without one).

    Overwrites re-encrypt the whole mapping, so a legacy plaintext row is
    upgraded on its next write.
    """
    stored = configured().encrypt_env(dict(env))
    rec = session.get(ServerCredentialRecord, server_id)
    if rec is None:
        session.add(ServerCredentialRecord(server_id=server_id, env=stored))
    else:
        rec.env = stored

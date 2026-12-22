"""Server-side credential storage for stdio servers (FR-07).

The table itself (`ServerCredentialRecord`, `mcp_server_credentials`) lives in
`mcprouter.models` (adopted at integration); this module keeps the access
helpers. Values are credentials: never logged, never returned by the API
(only the variable NAMES are exposed).

Encryption-aware at rest — the format and the process key slot are owned by
`mcprouter.secrets` (single owner; nothing is redefined here). With a key
configured, `set_env` stores every value wrapped/encrypted and `get_env`
decrypts per value; plaintext rows written before a key existed keep reading
unchanged (dual-read — the migration window). Without a key the mode is
plaintext READ-ONLY: stored plaintext still reads, an encrypted value raises
`SecretsKeyError`, and writing NEW or CHANGED credentials is refused — an
empty write or an unchanged plaintext rewrite stays a no-op, so idempotent
re-registration/sync never breaks a keyless deployment.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from mcprouter.models import ServerCredentialRecord
from mcprouter.secrets import SecretsKeyError, current_key, decode_env, encode_env

__all__ = [
    "ServerCredentialRecord",
    "env_names",
    "get_env",
    "replace_stored_env",
    "set_env",
    "stored_env",
    "stored_envs",
]


def get_env(session: Session, server_id: str) -> dict[str, str]:
    """Stored credentials with every wrapped value decrypted.

    Dual-read (``secrets.decode_env``): plaintext values pass through
    unchanged, so pre-migration rows work before any key exists. Empty or
    missing row -> {}. Raises the curated secrets errors when the row cannot
    be read with the configured key: ``SecretsKeyError`` (encrypted row, no
    key) or ``SecretsDecryptError`` (wrong key / corrupt wrapper) — messages
    name MCPR_SECRETS_KEY and never carry key material."""
    rec = session.get(ServerCredentialRecord, server_id)
    if rec is None:
        return {}
    return decode_env(dict(rec.env), current_key())


def env_names(session: Session, server_ids: list[str]) -> dict[str, list[str]]:
    """Variable NAMES per server (safe to expose) — one query for many servers.

    Format-agnostic: encryption never touches the keys."""
    if not server_ids:
        return {}
    rows = session.scalars(
        select(ServerCredentialRecord).where(ServerCredentialRecord.server_id.in_(server_ids))
    )
    return {r.server_id: sorted(r.env) for r in rows}


def set_env(session: Session, server_id: str, env: dict[str, str]) -> None:
    """Store credentials: encrypted with the configured key, else plaintext.

    Keyless refusal applies ONLY to writes that would create or change secret
    material — a non-empty ``env`` with no stored row, or one holding
    different values: ``SecretsKeyError`` naming MCPR_SECRETS_KEY. An empty
    dict, or re-writing a row that already holds exactly these plaintext
    values, is a no-op (no raise, no write) so idempotent re-registration /
    sync never breaks a keyless deployment. With a key the row is (re)written
    encrypted even when the incoming values are plaintext — that rewrite is
    the forward migration path for a pre-existing plaintext row."""
    key = current_key()
    rec = session.get(ServerCredentialRecord, server_id)
    if key is None:
        if env and (rec is None or dict(rec.env) != env):
            raise SecretsKeyError(
                "cannot store or change server credentials: MCPR_SECRETS_KEY is not set"
            )
        return
    stored = encode_env(env, key)
    if rec is None:
        session.add(ServerCredentialRecord(server_id=server_id, env=stored))
    else:
        rec.env = stored


# --- ops surface: the secrets CLI's raw view ----------------------------------
# `python -m mcprouter.secrets` classifies and rewrites the column as it exists
# on disk, so it needs the RAW representation (plaintext or ciphertext wrapper).
# Nothing else should read or write `rec.env` directly: request paths go through
# get_env/set_env. Values are still credentials — never print or log them.


def stored_envs(session: Session) -> list[tuple[str, dict[str, str]]]:
    """``(server_id, env)`` for every credential row, ordered by server id.

    Values are the RAW stored representation, not decrypted secrets: pass them
    to ``secrets.decode_env`` (or ``secrets.is_encrypted``) before use."""
    rows = session.scalars(
        select(ServerCredentialRecord).order_by(ServerCredentialRecord.server_id)
    )
    return [(r.server_id, dict(r.env)) for r in rows]


def stored_env(session: Session, server_id: str) -> dict[str, str] | None:
    """RAW stored values for one server, or None when no row exists.

    Re-reads after ``session.expire`` so a post-flush call returns what the
    database holds, which is how the CLI verifies a write round-trip."""
    rec = session.get(ServerCredentialRecord, server_id)
    return None if rec is None else dict(rec.env)


def replace_stored_env(session: Session, server_id: str, env: dict[str, str]) -> None:
    """Overwrite one row's RAW column with exactly ``env`` — no encode step.

    The rollback surface: ``python -m mcprouter.secrets rollback`` restores
    decrypted plaintext through this, and the caller owns the transaction.
    Request paths must use ``set_env`` so a configured key always encrypts."""
    rec = session.get(ServerCredentialRecord, server_id)
    if rec is None:
        session.add(ServerCredentialRecord(server_id=server_id, env=dict(env)))
    else:
        rec.env = dict(env)

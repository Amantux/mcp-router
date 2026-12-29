"""Credential -> principal, env bootstrap, admin check (P-607 move).

Rules (all mutation-checked in tests/test_gateway_auth.py):

* A presented-but-invalid credential is ALWAYS 401 — never a silent downgrade
  to dev mode or to another identity.
* Only the `Authorization` header is consulted.
* Admin: `Authorization: Bearer <admin token>`. Unset admin token outside dev
  mode => admin endpoints are 403 (fail closed). An agent key is never an
  admin credential, and bootstrap refuses an agent key equal to the admin token.
"""

from __future__ import annotations

import hmac
import logging
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from mcprouter.auth.config import (
    SecurityConfig,
    dev_mode_active,
    dev_principal,
    warn_dev_once,
)
from mcprouter.auth.keys import (
    AgentKeysConfigError,
    AuthenticationError,
    hash_key,
    parse_agent_keys,
    parse_bearer,
)
from mcprouter.models import AgentPrincipal, utcnow
from mcprouter.settings import Settings

log = logging.getLogger(__name__)

#: One ``last_used_at`` write per principal per this window: activity is a
#: coarse signal, and a write per request would turn every tool call into DML.
LAST_USED_STAMP_S = 60.0


def bootstrap_principals(session: Session, settings: Settings, config: SecurityConfig) -> int:
    """Upsert principals from settings.agent_keys (hash only). Returns the count.

    Ownership, per row:

    * created here -> `managed_by='env'`; the env owns the key.
    * `rotated_at` set -> the API rotation owns the key: the env NEVER rewrites
      `key_hash` (that is what used to revive a retired key on every restart).
      A stale env entry for that agent is reported once as
      `auth.bootstrap.stale_env`, naming the agent id only — never the key or
      its hash — and startup continues.
    * anything else (never rotated) -> the env wins, as before: changing
      `MCPR_AGENT_KEYS` and restarting remains a supported way to rotate.
    """
    pairs = parse_agent_keys(settings.agent_keys)
    if len({key for _, key in pairs}) != len(pairs):
        raise AgentKeysConfigError("MCPR_AGENT_KEYS reuses one key for several agents")
    for agent_id, key in pairs:
        key_hash = hash_key(key)
        if config.admin_token_hash and hmac.compare_digest(key_hash, config.admin_token_hash):
            raise AgentKeysConfigError(
                f"MCPR_AGENT_KEYS key for agent '{agent_id}' equals MCPR_ADMIN_TOKEN; use distinct"
                " credentials"
            )
        existing = session.scalars(
            select(AgentPrincipal).where(AgentPrincipal.agent_id == agent_id)
        ).one_or_none()
        if existing is None:
            session.add(AgentPrincipal(agent_id=agent_id, key_hash=key_hash, managed_by="env"))
        elif existing.rotated_at is not None:
            if not hmac.compare_digest(existing.key_hash, key_hash):
                log.warning("auth.bootstrap.stale_env agent=%s", agent_id)
        else:
            existing.managed_by = "env"
            if not hmac.compare_digest(existing.key_hash, key_hash):
                existing.key_hash = key_hash
    session.flush()
    if pairs:
        log.info("auth.bootstrap principals=%d", len(pairs))
    return len(pairs)


def match_principal(session: Session, token: str) -> AgentPrincipal | None:
    presented = hash_key(token)
    # ONE indexed query (ix_agent_principals_key_hash, migration 0002) instead
    # of a full-table scan per request. The lookup key is the SHA-256 of the
    # presented secret, so index timing reveals nothing usable about any stored
    # key; the hit is still confirmed with compare_digest. LIMIT 2 is enough to
    # see a key shared by two principals.
    candidates = session.scalars(
        select(AgentPrincipal).where(AgentPrincipal.key_hash == presented).limit(2)
    ).all()
    matches = [p for p in candidates if hmac.compare_digest(presented, p.key_hash)]
    # Exactly one match or nothing: a key shared by two principals names no
    # one (never "last wins").
    if len(matches) != 1 or not matches[0].enabled:
        return None
    return matches[0]


def _stamp_last_used(session: Session, principal: AgentPrincipal) -> None:
    """Best-effort, at most once per window, never fails authentication.

    The principal is already expunged, so a commit cannot expire the object the
    caller holds. The UPDATE is conditional on the stored value being stale, so
    concurrent requests race to one row write and the rest are no-ops; it is
    keyed by primary key (no scan) and Python computes the cutoff (no SQL
    interval literal, so the same statement runs on every supported DB).
    """
    now = utcnow()
    try:
        result = cast(
            CursorResult[Any],
            session.execute(
                update(AgentPrincipal)
                .where(
                    AgentPrincipal.id == principal.id,
                    or_(
                        AgentPrincipal.last_used_at.is_(None),
                        AgentPrincipal.last_used_at < now - timedelta(seconds=LAST_USED_STAMP_S),
                    ),
                )
                .values(last_used_at=now)
                # The returned principal is detached: nothing to synchronise.
                .execution_options(synchronize_session=False)
            ),
        )
        if result.rowcount:
            session.commit()
    except SQLAlchemyError:
        session.rollback()
        log.warning("auth.last_used_stamp_failed agent=%s", principal.agent_id)


def resolve_principal(
    session: Session, config: SecurityConfig, authorization: str | None
) -> AgentPrincipal:
    """The single agent-auth decision, shared by REST and the MCP gateway.

    A successful match also best-effort stamps ``last_used_at`` (at most once
    per ``LAST_USED_STAMP_S``) and commits that one write; callers pass a
    request-scoped session, so nothing else is pending in it. A stamp failure
    is logged and never fails authentication.
    """
    token = parse_bearer(authorization)
    if token is None:
        if dev_mode_active(session, config):
            warn_dev_once()
            return dev_principal(config)
        raise AuthenticationError()
    principal = match_principal(session, token)
    if principal is None:
        raise AuthenticationError()
    session.expunge(principal)
    _stamp_last_used(session, principal)
    return principal


def check_admin(session: Session, config: SecurityConfig, authorization: str | None) -> None:
    """Raises AuthenticationError (401) or PermissionError (403)."""
    if config.admin_token_hash is None:
        if dev_mode_active(session, config):
            warn_dev_once()
            return
        raise PermissionError("admin token not configured")
    token = parse_bearer(authorization)
    if token is None or not hmac.compare_digest(hash_key(token), config.admin_token_hash):
        raise AuthenticationError("invalid or missing admin token")


def is_admin_bearer(config: SecurityConfig, authorization: str | None) -> bool:
    """True iff `authorization` is a well-formed Bearer whose token IS the admin
    token (constant-time compare). Never raises and never grants anything by
    itself: callers that branch on it still authenticate the other branch
    with resolve_principal. False when no admin token is configured."""
    if config.admin_token_hash is None:
        return False
    try:
        token = parse_bearer(authorization)
    except AuthenticationError:
        return False
    return token is not None and hmac.compare_digest(hash_key(token), config.admin_token_hash)

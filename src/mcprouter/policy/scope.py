"""Routing pre-filter (`interfaces.ScopeFilter`) backed by the ONE policy
implementation, `policy.engine.evaluate`.

Routing narrows within this scope and never widens it; the gateway re-runs
`evaluate` on exposure and the execution manager on every call, so this is a
pre-filter for ranking, not the authorization boundary. Deny by default: an
unknown or disabled agent, or one with no rules, gets an empty scope.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.auth.config import (
    DEV_AGENT_ID,
    SecurityConfig,
    dev_mode_active,
    dev_principal,
)
from mcprouter.interfaces import ScopeFilter, ToolCandidate
from mcprouter.models import (
    AgentPrincipal,
    MCPServerRecord,
    MCPToolRecord,
    PolicyRule,
    SkillRecord,
    SkillSourceRecord,
)
from mcprouter.policy.engine import Decision, evaluate, evaluate_skill, rule_kind

ScopeResolver = Callable[[str], ScopeFilter]


class DenyAllScope:
    def server_ids(self) -> list[str] | None:
        return []

    def fingerprint(self) -> str:
        return "deny-all"

    def permits(self, candidate: ToolCandidate) -> bool:
        return False


class PolicyScope:
    """A principal's rules, evaluated per candidate with `policy.engine.evaluate`."""

    def __init__(self, principal: AgentPrincipal, rules: Sequence[PolicyRule]) -> None:
        self._principal = principal
        self._rules = list(rules)

    def principal_max_skills(self) -> int | None:
        """The principal's skills ceiling; None = no ceiling of its own.
        Non-int (corrupt) values fail closed to 0."""
        value = self._principal.max_skills
        return value if value is None or isinstance(value, int) else 0

    def server_ids(self) -> list[str] | None:
        if not self._principal.enabled:
            return []
        # MCP servers only: skill rules key on skill SOURCE ids, never servers.
        mine = [
            r
            for r in self._rules
            if r.agent_id == self._principal.agent_id and rule_kind(r) == "tool"
        ]
        if any(r.server_id is None for r in mine):
            return None  # some rule spans every server; per-tool checks still apply
        return sorted({r.server_id for r in mine if r.server_id is not None})

    def fingerprint(self) -> str:
        """Stable hash of everything `permits`/`server_ids` read: the
        principal's identity + enabled flag and its full rule set. Route-cache
        key component (routing/cache.py); never an authorization input."""
        p = self._principal
        rules = sorted(
            (
                r.id or "",
                rule_kind(r),
                r.agent_id,
                r.server_id or "",
                r.tool_name or "",
                r.max_operation,
                bool(r.requires_approval),
            )
            for r in self._rules
        )
        blob = json.dumps([p.agent_id, bool(p.enabled), rules], separators=(",", ":"))
        return "policy:" + hashlib.sha256(blob.encode()).hexdigest()

    def explain(self, candidate: ToolCandidate) -> str:
        """Curated policy reason for one candidate (admin simulation only)."""
        return self.decision(candidate).reason

    def permits(self, candidate: ToolCandidate) -> bool:
        return self.decision(candidate).allow

    def decision(self, candidate: ToolCandidate) -> Decision:
        """The engine's verdict for one candidate. Public because a policy
        PREVIEW must decide candidates exactly as the live path does: preview
        and routing both run `policy.engine.evaluate` here — no second matcher
        exists to drift from the authorization core."""
        # Transient (never-added) records carrying exactly the fields evaluate reads.
        if candidate.kind == "skill":
            source = SkillSourceRecord(id=candidate.server_id, name=candidate.server_name)
            skill = SkillRecord(
                source_id=candidate.server_id,
                name=candidate.tool_name,
                operation=candidate.operation,
            )
            return evaluate_skill(self._principal, source, skill, self._rules)
        server = MCPServerRecord(id=candidate.server_id, name=candidate.server_name)
        tool = MCPToolRecord(
            server_id=candidate.server_id,
            name=candidate.tool_name,
            operation=candidate.operation,
        )
        return evaluate(self._principal, server, tool, self._rules)


def resolve_principal(
    session: Session, agent_id: str, security: SecurityConfig
) -> AgentPrincipal | None:
    """The principal for `agent_id`: its row, else the synthetic dev principal
    while dev mode is active (no keys, no admin token, zero principals). None
    means an unknown agent, which callers turn into a deny-all scope.

    One resolver for the live path and for the admin preview, so both answer
    "who is this agent" identically."""
    principal = session.scalars(
        select(AgentPrincipal).where(AgentPrincipal.agent_id == agent_id)
    ).one_or_none()
    if principal is not None:
        return principal
    if agent_id == DEV_AGENT_ID and dev_mode_active(session, security):
        # The synthetic dev principal has no row (dev mode only); it is still
        # subject to deny-by-default rules.
        return dev_principal(security)
    return None


def policy_scope_resolver(
    session_factory: sessionmaker[Session], security: SecurityConfig
) -> ScopeResolver:
    """agent_id -> PolicyScope from the CURRENT principal row and rules."""

    def resolve(agent_id: str) -> ScopeFilter:
        with session_factory() as s:
            principal = resolve_principal(s, agent_id, security)
            if principal is None:
                return DenyAllScope()
            rules = list(s.scalars(select(PolicyRule).where(PolicyRule.agent_id == agent_id)))
            s.expunge_all()
        return PolicyScope(principal, rules)

    return resolve

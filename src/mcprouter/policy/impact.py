"""Policy impact preview: what a rule change would allow that today's rules do
not, and vice versa.

`diff` is PURE — it takes no session, writes nothing, logs nothing, caches
nothing, and is never an authorization input. The authoritative decision for a
call stays `PolicyScope.permits` on the live rules; this module only describes
the change by asking the SAME matcher (`PolicyScope.decision` ->
`policy.engine.evaluate`) about both rule sets.

Semantics (the contract):

* Both scopes are built from the SAME principal; `candidates` is walked ONCE
  in the given order, calling `decision()` on each scope per candidate.
* `current` = the candidates the CURRENT rules allow. `added` = allowed after
  but not before. `removed` = allowed before but not after — so deleting a
  rule reports exactly the tools that rule was the only source of, and a
  second overlapping rule keeps its tools out of `removed`.
* `approval_added` / `approval_removed` count the tools allowed by BOTH rule
  sets whose `requires_approval` flips False->True / True->False. They are
  restricted to the both-permitted intersection, so an approval-only edit is
  `added=0 removed=0 approval_added=1`, never an all-zero "no impact".
* `added_sample` / `removed_sample` are the first `SAMPLE_SIZE` labels
  `"{server_name}.{tool_name}"` in candidate order (a hint for the UI, not a
  complete list).
* `leaves_empty` = the principal is enabled, the scan was NOT truncated,
  something was allowed before and nothing is allowed after — i.e. the edit
  locks the agent out. A capped scan may simply not have seen the tools the
  rules still permit, so `truncated` suppresses the alarm.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from mcprouter.interfaces import ToolCandidate
from mcprouter.models import AgentPrincipal, MCPServerRecord, MCPToolRecord, PolicyRule
from mcprouter.policy.scope import PolicyScope
from mcprouter.routing.retriever import eligibility_filters

MAX_CANDIDATES = 1000
SAMPLE_SIZE = 10


@dataclass(frozen=True)
class Impact:
    current: int
    added: int
    removed: int
    leaves_empty: bool
    added_sample: tuple[str, ...]
    removed_sample: tuple[str, ...]
    approval_added: int
    approval_removed: int


def diff(
    principal: AgentPrincipal,
    current_rules: Sequence[PolicyRule],
    proposed_rules: Sequence[PolicyRule],
    candidates: Iterable[ToolCandidate],
    *,
    truncated: bool = False,
) -> Impact:
    """The impact of replacing `current_rules` with `proposed_rules` for
    `principal`, measured over `candidates` (consumed once, in order).

    `truncated` says the candidate set was capped, which makes a total
    lock-out unprovable; see the module docstring for the full contract."""
    before = PolicyScope(principal, current_rules)
    after = PolicyScope(principal, proposed_rules)
    current = added = removed = allowed_after = 0
    approval_added = approval_removed = 0
    added_sample: list[str] = []
    removed_sample: list[str] = []

    for candidate in candidates:
        was = before.decision(candidate)
        now = after.decision(candidate)
        if was.allow:
            current += 1
        if now.allow:
            allowed_after += 1
        label = f"{candidate.server_name}.{candidate.tool_name}"
        if now.allow and not was.allow:
            added += 1
            if len(added_sample) < SAMPLE_SIZE:
                added_sample.append(label)
        elif was.allow and not now.allow:
            removed += 1
            if len(removed_sample) < SAMPLE_SIZE:
                removed_sample.append(label)
        elif was.allow and now.allow:  # the both-permitted intersection
            if not was.requires_approval and now.requires_approval:
                approval_added += 1
            elif was.requires_approval and not now.requires_approval:
                approval_removed += 1

    return Impact(
        current=current,
        added=added,
        removed=removed,
        # A capped scan may simply not have seen the tools the rules still allow.
        leaves_empty=principal.enabled and not truncated and current > 0 and allowed_after == 0,
        added_sample=tuple(added_sample),
        removed_sample=tuple(removed_sample),
        approval_added=approval_added,
        approval_removed=approval_removed,
    )


def load_candidates(session: Session) -> tuple[list[ToolCandidate], bool]:
    """Every routing-eligible tool, most-used first, capped at MAX_CANDIDATES.

    Eligibility is the ROUTING rule (`eligibility_filters`: tool enabled +
    available, server enabled and not offline), so the preview measures the
    population routing actually ranks. Returns `(candidates, truncated)`;
    `truncated` is True when the catalog holds more rows than the cap.
    """
    rows = session.execute(
        select(MCPToolRecord, MCPServerRecord.name)
        .join(MCPServerRecord, MCPToolRecord.server_id == MCPServerRecord.id)
        .where(*eligibility_filters())
        .order_by(
            MCPToolRecord.call_count.desc(),
            MCPServerRecord.name,
            MCPToolRecord.name,
            MCPToolRecord.id,
        )
        .limit(MAX_CANDIDATES + 1)
    ).all()
    truncated = len(rows) > MAX_CANDIDATES
    return [
        ToolCandidate(
            tool_id=tool.id,
            server_id=tool.server_id,
            tool_name=tool.name,
            server_name=server_name,
            description=tool.description,
            domain=tool.domain,
            operation=tool.operation,
            retrieval_score=0.0,
        )
        for tool, server_name in rows[:MAX_CANDIDATES]
    ], truncated

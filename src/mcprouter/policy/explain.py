"""Read-only explanation of an access decision (FR-07).

PURE: no I/O, no web framework, no database. The authoritative verdict is
`engine.evaluate` on the whole rule list; this module only walks that same list
ONE rule at a time so a caller can see which dimensions matched, whether each
rule's ceiling covers the tool, and what each rule alone would have decided.
Nothing here re-derives policy semantics by hand.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from mcprouter.models import AgentPrincipal, MCPServerRecord, MCPToolRecord, PolicyRule
from mcprouter.policy import engine
from mcprouter.policy.engine import Decision, RuleMatch

CURRENT_STATE_NOTE = (
    "Computed from the rules as they are now, not from the moment of the attempt: "
    "a rule deleted since cannot appear, and an edited rule shows only its creation time."
)
STICKY_APPROVAL_NOTE = (
    "Approval is sticky: any rule that matches this tool can require approval, so a "
    "single-rule allow may still need approval - a matching rule whose ceiling is too "
    "low still forces approval."
)


@dataclass(frozen=True)
class RuleExplanation:
    """One rule's contribution: which parts matched, whether its ceiling covers
    the operation, and the verdict this rule ALONE would produce."""

    rule: PolicyRule
    match: RuleMatch
    ceiling_covers: bool
    verdict: Decision


@dataclass(frozen=True)
class AccessExplanation:
    decision: Decision
    rules: tuple[RuleExplanation, ...]
    notes: tuple[str, ...]


def explain_access(
    principal: AgentPrincipal,
    server: MCPServerRecord,
    tool: MCPToolRecord,
    rules: Sequence[PolicyRule],
) -> AccessExplanation:
    """Explain `engine.evaluate(principal, server, tool, rules)` rule by rule."""
    decision = engine.evaluate(principal, server, tool, rules)
    explained = tuple(
        RuleExplanation(
            rule=rule,
            match=engine.match_parts(rule, principal.agent_id, tool.server_id, tool.name, "tool"),
            ceiling_covers=engine.ceiling_covers(rule.max_operation, tool.operation),
            verdict=engine.evaluate(principal, server, tool, [rule]),
        )
        for rule in rules
    )
    notes: tuple[str, ...] = (CURRENT_STATE_NOTE,)
    if decision.allow and decision.requires_approval:
        notes += (STICKY_APPROVAL_NOTE,)
    return AccessExplanation(decision=decision, rules=explained, notes=notes)

"""Read-only policy explanation — pure unit tests, no DB (see policy/explain.py)."""

from __future__ import annotations

from mcprouter.models import AgentPrincipal, MCPServerRecord, MCPToolRecord, PolicyRule
from mcprouter.policy.engine import Decision, RuleMatch
from mcprouter.policy.explain import (
    CURRENT_STATE_NOTE,
    STICKY_APPROVAL_NOTE,
    AccessExplanation,
    explain_access,
)


def _principal(agent_id: str = "alice", enabled: bool = True) -> AgentPrincipal:
    return AgentPrincipal(id="p-" + agent_id, agent_id=agent_id, key_hash="x", enabled=enabled)


def _server(sid: str = "srv-1", name: str = "github") -> MCPServerRecord:
    return MCPServerRecord(id=sid, name=name, transport="stdio", enabled=True)


def _tool(name: str = "list_issues", op: str = "read", sid: str = "srv-1") -> MCPToolRecord:
    return MCPToolRecord(id="t-" + name, server_id=sid, name=name, operation=op, schema_hash="h")


def _rule(
    agent_id: str = "alice",
    server_id: str | None = None,
    tool_name: str | None = None,
    max_operation: str = "read",
    requires_approval: bool = False,
    rid: str = "r1",
    resource_kind: str = "tool",
) -> PolicyRule:
    return PolicyRule(
        id=rid,
        agent_id=agent_id,
        server_id=server_id,
        tool_name=tool_name,
        max_operation=max_operation,
        requires_approval=requires_approval,
        resource_kind=resource_kind,
    )


def test_no_rules_denies_with_no_rule_explanations() -> None:
    x = explain_access(_principal(), _server(), _tool(), [])
    assert x.decision == Decision(
        allow=False, requires_approval=False, reason="no matching policy rule"
    )
    assert x.rules == ()
    assert x.notes == (CURRENT_STATE_NOTE,)


def test_matching_rule_with_too_low_ceiling_explains_the_ceiling() -> None:
    rule = _rule(max_operation="read")
    x = explain_access(_principal(), _server(), _tool(op="write"), [rule])
    assert x.decision.allow is False
    assert x.decision.reason == "operation 'write' exceeds policy ceiling"
    assert len(x.rules) == 1
    assert x.rules[0].match == RuleMatch(kind=True, agent=True, server=True, tool=True)
    assert x.rules[0].ceiling_covers is False


def test_read_tool_with_read_rule_allows_and_attributes_the_rule() -> None:
    x = explain_access(_principal(), _server(), _tool(op="read"), [_rule(rid="r1")])
    assert x.decision.allow is True
    assert x.decision.rule_id == "r1"
    assert x.rules[0].verdict.allow is True
    assert x.notes == (CURRENT_STATE_NOTE,)


def test_sticky_approval_from_a_second_rule_keeps_the_first_rules_own_allow() -> None:
    broad = _rule(rid="a", max_operation="read")
    sticky = _rule(rid="b", max_operation="read", requires_approval=True)
    x = explain_access(_principal(), _server(), _tool(op="read"), [broad, sticky])
    assert x.decision.allow is True
    assert x.decision.requires_approval is True
    assert x.notes == (CURRENT_STATE_NOTE, STICKY_APPROVAL_NOTE)
    assert x.rules[0].verdict.allow is True
    assert x.rules[0].verdict.requires_approval is False


def test_glob_near_miss_explains_the_tool_dimension() -> None:
    x = explain_access(_principal(), _server(), _tool(name="listing"), [_rule(tool_name="list_*")])
    assert x.rules[0].match == RuleMatch(kind=True, agent=True, server=True, tool=False)
    assert x.rules[0].verdict.reason == "no matching policy rule"


def test_unknown_operation_is_covered_only_by_an_execute_ceiling() -> None:
    execute = _rule(rid="exec", max_operation="execute")
    write = _rule(rid="write", max_operation="write")
    x = explain_access(_principal(), _server(), _tool(op="weird"), [execute, write])
    assert x.rules[0].ceiling_covers is True
    assert x.rules[1].ceiling_covers is False
    # Under the write-only list the unknown operation exceeds the ceiling.
    write_only = explain_access(_principal(), _server(), _tool(op="weird"), [write])
    assert write_only.decision.reason == "operation 'execute' exceeds policy ceiling"
    assert write_only.decision.allow is False


def test_decision_agrees_with_the_per_rule_verdicts() -> None:
    rules = [
        _rule(rid="r1", max_operation="read"),
        _rule(rid="r2", max_operation="read"),
        # Matches but can never permit — yet its approval flag is still sticky.
        _rule(rid="r3", max_operation="bogus", requires_approval=True),
    ]
    x = explain_access(_principal(), _server(), _tool(op="read"), rules)
    assert x.decision.allow == any(r.verdict.allow for r in x.rules)
    assert x.decision.rule_id == min(r.rule.id for r in x.rules if r.verdict.allow)
    assert x.decision.requires_approval == any(
        r.rule.requires_approval
        for r in x.rules
        if all((r.match.kind, r.match.agent, r.match.server, r.match.tool))
    )
    assert x.decision.requires_approval is True


def test_other_agent_and_skill_rules_are_explained_as_non_matching() -> None:
    other_agent = _rule(rid="other", agent_id="bob")
    skill = _rule(rid="skill", resource_kind="skill")
    x: AccessExplanation = explain_access(_principal(), _server(), _tool(), [other_agent, skill])
    assert x.rules[0].match.agent is False
    assert x.rules[1].match.kind is False
    for r in x.rules:
        assert r.verdict.reason == "no matching policy rule"
    assert x.decision.allow is False

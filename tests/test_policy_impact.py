"""Policy impact preview: the pure diff (same matcher as the live path) and the
routing-eligible candidate loader. Unit cases are in-memory; the loader runs
against the test database."""

from __future__ import annotations

from mcprouter.interfaces import ToolCandidate
from mcprouter.models import AgentPrincipal, PolicyRule
from mcprouter.policy import impact
from mcprouter.policy.impact import Impact, diff, load_candidates
from tests.support.registry_fixtures import make_server, make_tool

from .conftest import requires_db


def _principal(enabled: bool = True) -> AgentPrincipal:
    return AgentPrincipal(id="p1", agent_id="a1", key_hash="h", enabled=enabled, max_tools=50)


def _rule(
    server_id: str | None = "s1",
    tool_name: str | None = None,
    max_operation: str = "read",
    requires_approval: bool = False,
    rid: str = "r1",
) -> PolicyRule:
    return PolicyRule(
        id=rid,
        agent_id="a1",
        server_id=server_id,
        tool_name=tool_name,
        max_operation=max_operation,
        requires_approval=requires_approval,
    )


def _cand(server: str = "s1", name: str = "get_issues", operation: str = "read") -> ToolCandidate:
    return ToolCandidate(
        tool_id=f"{server}.{name}",
        server_id=server,
        tool_name=name,
        server_name=server,
        description="",
        domain=None,
        operation=operation,
        retrieval_score=0.0,
    )


def test_create_grants_only_what_the_new_rule_permits_within_its_ceiling() -> None:
    candidates = [
        _cand("s1", "get_issues", "read"),
        _cand("s1", "push_commit", "write"),
        _cand("s2", "get_bugs", "read"),
    ]
    result = diff(_principal(), [], [_rule(server_id="s1", max_operation="read")], candidates)
    assert result.current == 0
    assert result.added == 1  # the read tool on s1; the write tool exceeds the ceiling
    assert result.removed == 0
    assert result.added_sample == ("s1.get_issues",)
    assert result.removed_sample == ()
    assert result.approval_added == 0 and result.approval_removed == 0
    assert result.leaves_empty is False  # nothing was allowed before


def test_narrowing_patch_reports_both_sides() -> None:
    candidates = [_cand("s1", "get_issues"), _cand("s1", "list_issues")]
    current = [_rule(tool_name="get_*")]
    proposed = [_rule(tool_name="list_*")]
    result = diff(_principal(), current, proposed, candidates)
    assert result.current == 1
    assert result.added == 1 and result.removed == 1
    assert result.added_sample == ("s1.list_issues",)
    assert result.removed_sample == ("s1.get_issues",)


def test_delete_reports_only_the_tools_that_rule_alone_allowed() -> None:
    candidates = [_cand("s1", "get_issues"), _cand("s1", "get_bugs")]
    alone = _rule(tool_name="get_*", rid="r1")
    overlapping = _rule(tool_name="get_issues", rid="r2")
    result = diff(_principal(), [alone, overlapping], [overlapping], candidates)
    assert result.current == 2
    assert result.removed == 1  # get_issues is still permitted by the second rule
    assert result.removed_sample == ("s1.get_bugs",)
    assert result.added == 0


def test_rule_matching_nothing_is_all_zeros() -> None:
    result = diff(
        _principal(),
        [],
        [_rule(tool_name="nope_*", max_operation="execute")],
        [_cand("s1", "get_issues")],
    )
    assert result == Impact(
        current=0,
        added=0,
        removed=0,
        leaves_empty=False,
        added_sample=(),
        removed_sample=(),
        approval_added=0,
        approval_removed=0,
    )


def test_disabled_principal_never_leaves_the_agent_empty() -> None:
    candidates = [_cand("s1", "get_issues")]
    result = diff(
        _principal(enabled=False),
        [],
        [_rule(max_operation="execute")],
        candidates,
    )
    assert result.added == 0 and result.current == 0
    assert result.leaves_empty is False


def test_approval_only_change_is_visible_on_both_sides() -> None:
    candidates = [_cand("s1", "get_issues")]
    plain = _rule()
    guarded = _rule(requires_approval=True)
    added = diff(_principal(), [plain], [guarded], candidates)
    assert (added.added, added.removed) == (0, 0)
    assert added.approval_added == 1 and added.approval_removed == 0
    removed = diff(_principal(), [guarded], [plain], candidates)
    assert (removed.added, removed.removed) == (0, 0)
    assert removed.approval_added == 0 and removed.approval_removed == 1


def test_samples_are_the_first_ten_labels_in_candidate_order() -> None:
    candidates = [_cand("s1", f"tool_{i:02d}") for i in range(12)]
    result = diff(_principal(), [], [_rule(max_operation="execute")], candidates)
    assert result.added == 12
    assert len(result.added_sample) == impact.SAMPLE_SIZE == 10
    assert result.added_sample == tuple(f"s1.tool_{i:02d}" for i in range(10))


def test_leaves_empty_only_when_the_whole_scan_was_seen() -> None:
    candidates = [_cand("s1", "get_issues")]
    current = [_rule()]
    proposed: list[PolicyRule] = []  # the edit removes the last rule
    assert diff(_principal(), current, proposed, candidates).leaves_empty is True
    assert diff(_principal(), current, proposed, candidates, truncated=True).leaves_empty is False


@requires_db
def test_load_candidates_orders_by_usage_then_names_and_excludes_ineligible(db) -> None:  # noqa: ANN001
    with db() as s:
        alpha = make_server(s, "alpha")
        zeta = make_server(s, "zeta")
        beta = make_server(s, "beta")
        make_tool(s, alpha, "b", call_count=5)
        a_tool = make_tool(s, alpha, "a", call_count=5)  # tie on count: server then tool name
        make_tool(s, zeta, "a", call_count=0)
        # Ineligible for routing, however popular: disabled/unavailable tool,
        # disabled server, offline server.
        make_tool(s, beta, "off", call_count=9, enabled=False)
        make_tool(s, beta, "gone", call_count=9, available=False)
        down = make_server(s, "down")
        down.enabled = False
        away = make_server(s, "away")
        away.status = "offline"
        make_tool(s, down, "t", call_count=9)
        make_tool(s, away, "t", call_count=9)
        s.commit()

    with db() as s:
        candidates, truncated = load_candidates(s)

    assert truncated is False
    assert [(c.server_name, c.tool_name) for c in candidates] == [
        ("alpha", "a"),
        ("alpha", "b"),
        ("zeta", "a"),
    ]
    first = candidates[0]
    assert first.kind == "tool" and first.retrieval_score == 0.0
    assert first.server_id == alpha.id and first.tool_id == a_tool.id
    assert first.operation == "unknown"  # classifier default, escalated to execute
    assert first.domain is None


@requires_db
def test_load_candidates_reports_truncation_at_the_cap(db, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(impact, "MAX_CANDIDATES", 2)
    with db() as s:
        srv = make_server(s, "srv")
        for name in ("a", "b", "c"):
            make_tool(s, srv, name)
        s.commit()

    with db() as s:
        candidates, truncated = load_candidates(s)

    assert truncated is True
    assert [c.tool_name for c in candidates] == ["a", "b"]

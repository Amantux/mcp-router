"""REST: GET /api/v1/policy/explain — admin, read-only access explanation (FR-07)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api import deps_auth
from mcprouter.api.deps_auth import configure_security
from mcprouter.api.routes_policy import router
from mcprouter.models import ExecutionRecord, PolicyRule
from mcprouter.settings import Settings
from tests.support.execution import KEYS, Catalog, add_rule, seed

from .conftest import TEST_DB_URL, requires_db

pytestmark = requires_db

ADMIN = "admin_" + "q" * 40
H_ADMIN = {"Authorization": f"Bearer {ADMIN}"}
EXPLAIN = "/api/v1/policy/explain"
TOP_LEVEL = {"agentId", "tool", "decision", "rules", "computedAt", "notes"}


@pytest.fixture()
def env(sec_db: sessionmaker[Session]) -> Iterator[tuple[TestClient, Catalog]]:
    deps_auth._reset_dev_warning_for_tests()
    cat = seed(sec_db, [("github", "list_issues", "read")])
    app = FastAPI()
    app.state.settings = Settings(database_url=TEST_DB_URL)
    app.state.engine = sec_db.kw["bind"]
    app.state.session_factory = sec_db
    configure_security(app, {"MCPR_ADMIN_TOKEN": ADMIN})
    app.include_router(router)
    yield TestClient(app), cat


def _params(cat: Catalog) -> dict[str, str]:
    return {"agentId": "alice", "toolId": cat.tools["github.list_issues"].id}


def test_admin_gets_the_verdict_and_each_rule(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, cat = env
    rule = add_rule(
        sec_db,
        "alice",
        server_id=cat.servers["github"].id,
        tool_name="list_*",
        max_operation="read",
        requires_approval=True,
    )
    # A skill rule can never match a tool: the route filters it out entirely.
    with sec_db() as s:
        s.add(PolicyRule(agent_id="alice", resource_kind="skill", max_operation="execute"))
        s.commit()

    r = c.get(EXPLAIN, params=_params(cat), headers=H_ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == TOP_LEVEL
    assert body["agentId"] == "alice"
    assert body["tool"] == {
        "id": cat.tools["github.list_issues"].id,
        "name": "list_issues",
        "serverId": cat.servers["github"].id,
        "serverName": "github",
        "operation": "read",
        "effectiveOperation": "read",
    }
    assert body["decision"] == {
        "allow": True,
        "requiresApproval": True,  # sticky: the matching rule requires approval
        "reason": "allowed; approval required",  # engine's curated reason
        "ruleId": rule.id,
    }
    assert [x["id"] for x in body["rules"]] == [rule.id]
    explained = body["rules"][0]
    assert explained["resourceKind"] == "tool"
    assert explained["serverId"] == cat.servers["github"].id
    assert explained["toolName"] == "list_*"
    assert explained["maxOperation"] == "read"
    assert explained["requiresApproval"] is True
    assert explained["match"] == {"kind": True, "agent": True, "server": True, "tool": True}
    assert explained["ceilingCovers"] is True
    assert explained["verdict"] == {
        "allow": True,
        "requiresApproval": True,
        "reason": "allowed; approval required",
    }
    assert body["notes"]  # current-state caveat, always present
    assert body["computedAt"]


def test_agent_keys_and_anonymous_are_refused(env: tuple[TestClient, Catalog]) -> None:
    c, cat = env
    params = _params(cat)
    headers = {"Authorization": f"Bearer {KEYS['alice']}"}
    assert c.get(EXPLAIN, params=params).status_code == 401
    assert c.get(EXPLAIN, params=params, headers=headers).status_code == 401


def test_unknown_agent_and_tool_are_404(env: tuple[TestClient, Catalog]) -> None:
    c, cat = env
    params = _params(cat)
    r = c.get(EXPLAIN, params={**params, "agentId": "nobody"}, headers=H_ADMIN)
    assert r.status_code == 404
    assert r.json()["detail"] == "principal not found"
    r = c.get(EXPLAIN, params={**params, "toolId": "no-such-tool"}, headers=H_ADMIN)
    assert r.status_code == 404
    assert r.json()["detail"] == "Tool not found."


def test_explain_writes_no_audit_row(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, cat = env

    def rows() -> int:
        with sec_db() as s:
            return int(s.scalar(select(func.count()).select_from(ExecutionRecord)) or 0)

    before = rows()
    assert c.get(EXPLAIN, params=_params(cat), headers=H_ADMIN).status_code == 200
    assert rows() == before == 0

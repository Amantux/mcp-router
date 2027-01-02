"""POST /api/v1/policy-rules/preview (admin, read-only): the impact numbers and
the proof that a preview leaves the rules and the policy generation untouched."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter import generation
from mcprouter.api import deps_auth, routes_policy
from mcprouter.api.deps_auth import configure_security
from mcprouter.models import PolicyRule
from mcprouter.settings import Settings
from tests.support.execution import KEYS, Catalog, add_rule, seed

from .conftest import TEST_DB_URL, requires_db

pytestmark = requires_db

ADMIN = "admin_" + "p" * 40
H_ADMIN = {"Authorization": f"Bearer {ADMIN}"}
H_AGENT = {"Authorization": f"Bearer {KEYS['alice']}"}
PATH = "/api/v1/policy-rules/preview"


@pytest.fixture()
def env(sec_db: sessionmaker[Session]) -> Iterator[tuple[TestClient, Catalog]]:
    deps_auth._reset_dev_warning_for_tests()
    cat = seed(
        sec_db,
        [
            ("github", "list_issues", "read"),
            ("github", "list_repos", "read"),
            ("shell", "run", "execute"),
        ],
    )
    app = FastAPI()
    app.state.settings = Settings(database_url=TEST_DB_URL)
    app.state.engine = sec_db.kw["bind"]
    app.state.session_factory = sec_db
    configure_security(app, {"MCPR_ADMIN_TOKEN": ADMIN})
    app.include_router(routes_policy.router)
    yield TestClient(app), cat


def _preview(c: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    r = c.post(PATH, json=body, headers=H_ADMIN)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _create(**rule: Any) -> dict[str, Any]:
    return {"mode": "create", "rule": {"agentId": "alice"} | rule}


# ------------------------------------------------------------------ impacts
def test_create_reports_the_newly_permitted_tools(env: tuple[TestClient, Catalog]) -> None:
    c, cat = env
    body = _preview(
        c,
        _create(serverId=cat.servers["github"].id, toolName="list_*", maxOperation="read"),
    )
    assert body["supported"] is True and body["note"] is None and body["truncated"] is False
    agent = body["agent"]
    assert agent["agentId"] == "alice" and agent["name"] == "alice" and agent["enabled"] is True
    assert (agent["current"], agent["added"], agent["removed"]) == (0, 2, 0)
    assert agent["addedSample"] == ["github.list_issues", "github.list_repos"]
    assert agent["removedSample"] == []
    assert agent["approvalAdded"] == 0 and agent["approvalRemoved"] == 0
    assert agent["leavesEmpty"] is False


def test_patch_reports_both_added_and_removed(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, _ = env
    rid = add_rule(sec_db, "alice", tool_name="list_*").id
    body = {"mode": "patch", "ruleId": rid, "patch": {"toolName": "run", "maxOperation": "execute"}}
    agent = _preview(c, body)["agent"]
    assert (agent["current"], agent["added"], agent["removed"]) == (2, 1, 2)
    assert agent["addedSample"] == ["shell.run"]
    assert agent["removedSample"] == ["github.list_issues", "github.list_repos"]


def test_delete_reports_only_the_tools_that_rule_alone_allowed(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, cat = env
    github = cat.servers["github"].id
    rid = add_rule(sec_db, "alice", server_id=github, tool_name="list_*").id
    add_rule(sec_db, "alice", server_id=github, tool_name="list_issues")
    agent = _preview(c, {"mode": "delete", "ruleId": rid})["agent"]
    assert (agent["current"], agent["added"], agent["removed"]) == (2, 0, 1)
    assert agent["removedSample"] == ["github.list_repos"]


def test_rule_matching_nothing_reports_all_zeros(env: tuple[TestClient, Catalog]) -> None:
    c, _ = env
    agent = _preview(c, _create(toolName="nope_*", maxOperation="execute"))["agent"]
    assert (agent["current"], agent["added"], agent["removed"]) == (0, 0, 0)
    assert agent["addedSample"] == [] and agent["removedSample"] == []
    assert agent["leavesEmpty"] is False


def test_leaves_empty_when_the_last_tools_go(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, cat = env
    rid = add_rule(sec_db, "alice", server_id=cat.servers["github"].id, tool_name="list_*").id
    agent = _preview(c, {"mode": "delete", "ruleId": rid})["agent"]
    assert (agent["current"], agent["removed"]) == (2, 2)
    assert agent["leavesEmpty"] is True


def test_disabled_principal_reports_zeroes_and_never_leaves_empty(
    env: tuple[TestClient, Catalog],
) -> None:
    c, cat = env
    pid = cat.principals["bob"].id
    disabled = c.patch(f"/api/v1/principals/{pid}", json={"enabled": False}, headers=H_ADMIN)
    assert disabled.status_code == 200
    body = {"mode": "create", "rule": {"agentId": "bob", "maxOperation": "execute"}}
    agent = _preview(c, body)["agent"]
    assert agent["enabled"] is False
    assert (agent["current"], agent["added"], agent["removed"]) == (0, 0, 0)
    assert agent["leavesEmpty"] is False


def test_approval_only_patch_is_not_an_all_zero_no_impact(
    env: tuple[TestClient, Catalog], sec_db: sessionmaker[Session]
) -> None:
    c, _ = env
    rid = add_rule(sec_db, "alice", tool_name="list_*").id
    body = {"mode": "patch", "ruleId": rid, "patch": {"requiresApproval": True}}
    agent = _preview(c, body)["agent"]
    assert (agent["current"], agent["added"], agent["removed"]) == (2, 0, 0)
    assert agent["approvalAdded"] == 2 and agent["approvalRemoved"] == 0


def test_skill_rule_is_unsupported_with_a_200(env: tuple[TestClient, Catalog]) -> None:
    c, _ = env
    body = _preview(c, _create(resourceKind="skill"))
    assert body["supported"] is False
    assert isinstance(body["note"], str) and body["note"]
    assert body["agent"] is None and body["truncated"] is False


# ------------------------------------------------------------------- errors
@pytest.mark.parametrize("headers", [None, H_AGENT])
def test_preview_is_admin_only(
    env: tuple[TestClient, Catalog], headers: dict[str, str] | None
) -> None:
    c, _ = env
    assert c.post(PATH, json={"mode": "delete", "ruleId": "x"}, headers=headers).status_code == 401


@pytest.mark.parametrize(
    "body",
    [{"mode": "patch", "ruleId": "nope", "patch": {}}, {"mode": "delete", "ruleId": "nope"}],
)
def test_unknown_rule_is_404(env: tuple[TestClient, Catalog], body: dict[str, Any]) -> None:
    c, _ = env
    r = c.post(PATH, json=body, headers=H_ADMIN)
    assert r.status_code == 404 and r.json()["detail"] == "rule not found"


@pytest.mark.parametrize(
    "body,detail",
    [
        (_create(agentId="nobody"), "agentId does not name a principal"),
        (
            {
                "mode": "create",
                "rule": {"agentId": "alice", "serverId": "00000000-0000-0000-0000-000000000000"},
            },
            "serverId does not name a server",
        ),
    ],
)
def test_unknown_refs_are_422_like_the_save_route(
    env: tuple[TestClient, Catalog], body: dict[str, Any], detail: str
) -> None:
    c, _ = env
    r = c.post(PATH, json=body, headers=H_ADMIN)
    assert r.status_code == 422 and r.json()["detail"] == detail


@pytest.mark.parametrize("body", [{"mode": "create"}, {"mode": "bogus"}, {"mode": "delete"}])
def test_invalid_discriminated_union_is_422(
    env: tuple[TestClient, Catalog], body: dict[str, Any]
) -> None:
    c, _ = env
    assert c.post(PATH, json=body, headers=H_ADMIN).status_code == 422


# --------------------------------------------------------------- read-only
def test_preview_never_writes_or_bumps(
    env: tuple[TestClient, Catalog],
    sec_db: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    c, cat = env
    rid = add_rule(sec_db, "alice", server_id=cat.servers["github"].id, tool_name="list_*").id

    def rows() -> list[tuple[Any, ...]]:
        with sec_db() as s:
            return [
                (
                    r.id,
                    r.agent_id,
                    r.resource_kind,
                    r.server_id,
                    r.tool_name,
                    r.max_operation,
                    r.requires_approval,
                    r.created_at,
                )
                for r in s.scalars(select(PolicyRule).order_by(PolicyRule.id))
            ]

    before, generation_before = rows(), generation.policy_generation()
    with caplog.at_level(logging.DEBUG, logger="mcprouter.api.routes_policy"):
        created = _preview(c, _create(serverId=cat.servers["shell"].id, toolName="run"))
        patched = _preview(c, {"mode": "patch", "ruleId": rid, "patch": {"requiresApproval": True}})
        deleted = _preview(c, {"mode": "delete", "ruleId": rid})
    assert created["supported"] and patched["supported"] and deleted["supported"]
    assert rows() == before
    assert generation.policy_generation() == generation_before
    assert [r for r in caplog.records if r.name == "mcprouter.api.routes_policy"] == []

"""POST /api/v1/config/import — dry-run-first, create-only restore.

The invariant: import creates what is missing and restores reviewed tool
classifications; it never rewrites an existing server, skill source, policy rule
or principal, never creates a principal and never writes a credential. Every
other difference is a conflict for the operator.

These tests pin that on a real database, including the transaction boundaries: a
dry run writes nothing, an aborted conflict writes nothing, ``onConflict=skip``
writes only the clean subset, and a failure mid-apply rolls the whole apply back.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api.app import create_app
from mcprouter.discovery import registry
from mcprouter.models import (
    ALL_METADATA,
    AgentPrincipal,
    MCPServerRecord,
    MCPToolRecord,
    PolicyRule,
    ServerCredentialRecord,
    SkillSourceRecord,
)
from mcprouter.settings import Settings

from .conftest import requires_db

pytestmark = requires_db

ADMIN = "admin_" + "e" * 40
H = {"Authorization": f"Bearer {ADMIN}"}
PATH = "/api/v1/config/import"
AGENT = "agent-one"
KEY_HASH = "hash" + "-value-9f2"
ENDPOINT = "https://mcp.example.test/mcp"
ANY_RULE_KEY = f"{AGENT}:tool:*:*"
TOOL_RULE_KEY = f"{AGENT}:tool:alpha:search"


@pytest.fixture()
def client(db: sessionmaker[Session], settings: Settings) -> Iterator[TestClient]:
    """The real app (migrations included) with an admin token configured."""
    yield TestClient(create_app(settings, env={"MCPR_ADMIN_TOKEN": ADMIN}))


# ---------------------------------------------------------------- documents
def _server(**over: Any) -> dict[str, Any]:
    """One document server: visible endpoint, credential NAMES only, one reviewed tool."""
    doc: dict[str, Any] = {
        "name": "alpha",
        "transport": "streamable-http",
        "endpoint": ENDPOINT,
        "endpointRedacted": False,
        "stdioCommand": None,
        "commandRedacted": False,
        "enabled": True,
        "envNames": ["API_TOKEN"],
        "reviewedTools": [
            {
                "name": "search",
                "domain": "catalog",
                "operation": "read",
                "capabilities": ["read"],
                "tags": ["web"],
            }
        ],
    }
    doc.update(over)
    return doc


def _source(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "gamma-skills",
        "kind": "directory",
        "location": "/opt/skills",
        "locationRedacted": False,
        "gitRef": None,
        "enabled": True,
        "syncIntervalS": 600,
    }
    doc.update(over)
    return doc


def _rule(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "agentId": AGENT,
        "resourceKind": "tool",
        "server": "alpha",
        "skillSource": None,
        "toolName": "search",
        "maxOperation": "read",
        "requiresApproval": False,
    }
    doc.update(over)
    return doc


def _any_rule() -> dict[str, Any]:
    return _rule(server=None, toolName=None, maxOperation="write")


def _principal() -> dict[str, Any]:
    """The agent, exactly as the seeded row holds it (import never creates one)."""
    return {
        "agentId": AGENT,
        "enabled": True,
        "maxTools": 8,
        "maxServers": None,
        "maxSkills": 3,
    }


def _doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schemaVersion": 1,
        "exportedAt": "2026-01-02T03:04:05Z",
        "servers": [_server()],
        "skillSources": [_source()],
        "policyRules": [_rule(), _any_rule()],
        "principals": [_principal()],
    }
    doc.update(over)
    return doc


# ------------------------------------------------------------------ helpers
def _seed_principal(
    db: sessionmaker[Session],
    *,
    max_tools: int = 8,
    max_servers: int | None = None,
    max_skills: int = 3,
) -> None:
    with db() as s, s.begin():
        s.add(
            AgentPrincipal(
                agent_id=AGENT,
                key_hash=KEY_HASH,
                max_tools=max_tools,
                max_servers=max_servers,
                max_skills=max_skills,
            )
        )


def _seed_server(db: sessionmaker[Session], **over: Any) -> str:
    with db() as s, s.begin():
        row = MCPServerRecord(
            **{"name": "alpha", "transport": "streamable-http", "endpoint": ENDPOINT, **over}
        )
        s.add(row)
        s.flush()  # the generated id is needed before the transaction commits
        return row.id


def _decision(body: dict[str, Any], kind: str, key: str) -> Any:
    matches = [d for d in body["decisions"] if d["kind"] == kind and d["key"] == key]
    assert len(matches) == 1, f"{kind} {key}: {body['decisions']}"
    return matches[0]


def _snapshot(db: sessionmaker[Session]) -> dict[str, list[str]]:
    """Every app table as rows serialized to text: counts and values at once."""
    tables = [table for meta in ALL_METADATA for table in meta.tables.values()]
    with db() as s:
        return {
            table.name: sorted(repr(tuple(row)) for row in s.execute(select(table)).all())
            for table in tables
        }


def _count(db: sessionmaker[Session], model: type[Any]) -> int:
    with db() as s:
        return len(s.scalars(select(model)).all())


# --------------------------------------------------------------------- apply
def test_import_into_an_empty_target_creates_everything_but_principals(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    """The agent has to exist first (import never creates one); everything else lands."""
    _seed_principal(db)
    r = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["schemaVersion"] == 1
    assert body["dryRun"] is False
    assert body["onConflict"] == "abort"
    assert _decision(body, "server", "alpha")["action"] == "create"
    assert _decision(body, "skillSource", "gamma-skills")["action"] == "create"
    assert _decision(body, "policyRule", TOOL_RULE_KEY)["action"] == "create"
    assert _decision(body, "policyRule", ANY_RULE_KEY)["action"] == "create"
    assert _decision(body, "principal", AGENT)["action"] == "skip"
    # No tool row exists yet: the classification is importable after a refresh.
    tool = _decision(body, "reviewedTool", "alpha/search")
    assert tool["action"] == "skip" and tool["reason"] == "tool not discovered yet"
    assert body["counts"] == {"create": 4, "update": 0, "skip": 2, "conflict": 0}

    with db() as s:
        server = s.scalar(select(MCPServerRecord).where(MCPServerRecord.name == "alpha"))
        assert server is not None
        assert (server.transport, server.endpoint, server.enabled) == (
            "streamable-http",
            ENDPOINT,
            True,
        )
        assert server.stdio_command is None
        source = s.scalar(select(SkillSourceRecord))
        assert source is not None
        assert (source.kind, source.location, source.sync_interval_s) == (
            "directory",
            "/opt/skills",
            600,
        )
        rules = {(r.server_id, r.tool_name): r.max_operation for r in s.scalars(select(PolicyRule))}
        assert rules == {(server.id, "search"): "read", (None, None): "write"}


def test_a_second_apply_reports_every_decision_as_skip_and_changes_nothing(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    first = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H)
    assert first.status_code == 200, first.text
    before = _snapshot(db)

    r = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert {d["action"] for d in body["decisions"]} == {"skip"}
    assert body["counts"] == {"create": 0, "update": 0, "skip": 6, "conflict": 0}
    assert _snapshot(db) == before


def test_import_never_writes_a_credential_or_creates_a_principal(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    """`envNames` is a NAMES-only hint: the values stay the operator's job."""
    _seed_principal(db)
    body = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H).json()
    assert [(gap["server"], gap["envNames"]) for gap in body["credentialsMissing"]] == [
        ("alpha", ["API_TOKEN"])
    ]
    assert "the export carries variable names only" in body["credentialsMissing"][0]["reason"]
    with db() as s:
        assert s.scalars(select(ServerCredentialRecord)).all() == []
        assert [p.agent_id for p in s.scalars(select(AgentPrincipal))] == [AGENT]
        # The key hash is untouched: the document never carried one.
        assert s.scalar(select(AgentPrincipal.key_hash)) == KEY_HASH


# ----------------------------------------------------------------- conflicts
def test_a_differing_transport_is_a_conflict_naming_the_field(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    _seed_server(db, transport="sse")
    body = client.post(PATH, json=_doc(), headers=H).json()
    decision = _decision(body, "server", "alpha")
    assert decision["action"] == "conflict"
    assert decision["fields"] == ["transport"]


def test_a_differing_max_operation_is_a_conflict(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    server_id = _seed_server(db)
    with db() as s, s.begin():
        s.add(
            PolicyRule(
                agent_id=AGENT,
                server_id=server_id,
                tool_name="search",
                max_operation="write",
            )
        )
    body = client.post(PATH, json=_doc(), headers=H).json()
    decision = _decision(body, "policyRule", TOOL_RULE_KEY)
    assert decision["action"] == "conflict"
    assert decision["fields"] == ["maxOperation"]


def test_differing_principal_caps_are_a_conflict(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db, max_tools=5)
    body = client.post(PATH, json=_doc(), headers=H).json()
    decision = _decision(body, "principal", AGENT)
    assert decision["action"] == "conflict"
    assert decision["fields"] == ["maxTools"]


def test_a_redacted_server_is_skipped_and_its_rule_waits_for_it(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    doc = _doc(
        servers=[_server(endpoint="https://mcp.example.test/mcp?redacted", endpointRedacted=True)]
    )
    body = client.post(PATH, json=doc, headers=H).json()
    decision = _decision(body, "server", "alpha")
    assert decision["action"] == "skip"
    assert decision["reason"].startswith("its endpoint or command was redacted")
    assert body["credentialsMissing"][0]["server"] == "alpha"
    assert "redacted" in body["credentialsMissing"][0]["reason"]
    # The rule cannot be created against a server this import did not create.
    rule = _decision(body, "policyRule", TOOL_RULE_KEY)
    assert rule["action"] == "skip"
    assert rule["reason"] == "its target 'alpha' was not imported"


# --------------------------------------------------------------- transactions
def test_a_dry_run_writes_nothing(client: TestClient, db: sessionmaker[Session]) -> None:
    _seed_principal(db)
    before = _snapshot(db)
    r = client.post(PATH, params={"onConflict": "skip"}, json=_doc(), headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dryRun"] is True
    assert body["onConflict"] == "skip"
    assert body["counts"]["create"] == 4
    assert _snapshot(db) == before


def test_apply_with_a_conflict_under_abort_is_409_and_writes_nothing(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    _seed_server(db, transport="sse")
    before = _snapshot(db)
    r = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H)
    assert r.status_code == 409, r.text
    body = r.json()
    # The body is the report itself, so a client renders the 409 like a 200.
    assert body["dryRun"] is False
    assert body["counts"]["conflict"] == 1
    assert _decision(body, "server", "alpha")["fields"] == ["transport"]
    assert _snapshot(db) == before


def test_on_conflict_skip_writes_only_the_clean_subset(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    _seed_server(db, transport="sse")
    r = client.post(PATH, params={"dryRun": "false", "onConflict": "skip"}, json=_doc(), headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["onConflict"] == "skip"
    assert body["counts"]["conflict"] == 1
    with db() as s:
        # The conflicting server keeps its own configuration.
        server = s.scalar(select(MCPServerRecord).where(MCPServerRecord.name == "alpha"))
        assert server is not None
        assert server.transport == "sse"
        # The clean objects were created, including the rule that names the
        # existing (same-named) server.
        assert s.scalar(select(SkillSourceRecord)) is not None
        assert {(r.server_id, r.tool_name) for r in s.scalars(select(PolicyRule))} == {
            (server.id, "search"),
            (None, None),
        }


def test_a_failure_mid_apply_rolls_back_and_names_the_object(
    client: TestClient, db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_principal(db)
    before = _snapshot(db)
    real = registry.register_server
    calls = {"n": 0}

    def flaky(session: Session, reg: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return real(session, reg)

    monkeypatch.setattr(registry, "register_server", flaky)
    doc = _doc(
        servers=[_server(), _server(name="beta", endpoint="https://beta.example.test/mcp")],
        policyRules=[_any_rule()],
    )
    r = client.post(PATH, params={"dryRun": "false"}, json=doc, headers=H)
    assert calls["n"] == 2  # the first server was written, then the second failed
    assert r.status_code == 500, r.text
    assert r.json()["detail"] == "server 'beta' could not be imported; nothing was written"
    # Never the exception text, never a document value.
    assert "boom" not in r.text
    assert ENDPOINT not in r.text
    assert _snapshot(db) == before


# ------------------------------------------------------------------ reviewed
def test_a_differing_reviewed_tool_is_restored_as_human(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    server_id = _seed_server(db)
    with db() as s, s.begin():
        s.add(
            MCPToolRecord(
                server_id=server_id,
                name="search",
                operation="write",
                schema_hash="h1",
                domain=None,
                capabilities=[],
                tags=[],
            )
        )
    r = client.post(PATH, params={"dryRun": "false"}, json=_doc(), headers=H)
    assert r.status_code == 200, r.text
    decision = _decision(r.json(), "reviewedTool", "alpha/search")
    assert decision["action"] == "update"
    assert set(decision["fields"]) == {"domain", "operation", "capabilities", "tags"}
    with db() as s:
        tool = s.scalar(select(MCPToolRecord).where(MCPToolRecord.name == "search"))
        assert tool is not None
        assert (tool.domain, tool.operation) == ("catalog", "read")
        assert tool.capabilities == ["read"] and tool.tags == ["web"]
        assert tool.classification_reviewed is True
        assert tool.classification_source == "human"


def test_an_equal_reviewed_tool_is_a_skip(client: TestClient, db: sessionmaker[Session]) -> None:
    _seed_principal(db)
    server_id = _seed_server(db)
    with db() as s, s.begin():
        s.add(
            MCPToolRecord(
                server_id=server_id,
                name="search",
                operation="read",
                schema_hash="h1",
                domain="catalog",
                capabilities=["read"],
                tags=["web"],
                classification_reviewed=True,
            )
        )
    body = client.post(PATH, json=_doc(), headers=H).json()
    assert _decision(body, "reviewedTool", "alpha/search")["action"] == "skip"
    assert body["counts"]["update"] == 0


# ------------------------------------------------------------------ rejected
def test_a_redacted_location_is_a_conflict(client: TestClient, db: sessionmaker[Session]) -> None:
    _seed_principal(db)
    doc = _doc(
        skillSources=[_source(location="https://git.example.test/s.web", locationRedacted=True)]
    )
    decision = _decision(
        client.post(PATH, json=doc, headers=H).json(), "skillSource", "gamma-skills"
    )
    assert decision["action"] == "conflict"
    assert decision["fields"] == ["location"]


@pytest.mark.parametrize(
    "doc",
    [
        _doc(schemaVersion=2),
        _doc(apiKey="sk-" + "live9f2c4a1b6d8e0f3a5c7"),
        {k: v for k, v in _doc().items() if k != "schemaVersion"},
    ],
    ids=["schema-version", "unknown-key", "missing-version"],
)
def test_a_document_that_is_not_version_1_is_422(
    client: TestClient, db: sessionmaker[Session], doc: dict[str, Any]
) -> None:
    _seed_principal(db)
    before = _snapshot(db)
    r = client.post(PATH, params={"dryRun": "false"}, json=doc, headers=H)
    assert r.status_code == 422, r.text
    assert "sk-live" not in r.text  # curated: the input is never echoed
    assert _snapshot(db) == before


def test_a_rule_naming_an_unknown_target_is_422(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    _seed_principal(db)
    doc = _doc(policyRules=[_rule(server="ghost")])
    r = client.post(PATH, json=doc, headers=H)
    assert r.status_code == 422, r.text
    assert "ghost" in r.json()["detail"]
    assert "neither the document nor the database" in r.json()["detail"]

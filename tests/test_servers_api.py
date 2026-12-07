"""/api/v1/servers: wire shape, validation, credentials write-only, refresh,
curated upstream errors, guarded delete."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from testbed.fleet import generate_fleet
from testbed.harness import InprocFleet, stdio_command_for_index, stdio_env

from mcprouter.api.app import create_app
from mcprouter.discovery import DiscoveryService
from mcprouter.mcpclient import Connector, ServerTarget
from mcprouter.models import (
    ExecutionRecord,
    MCPServerRecord,
    MCPToolRecord,
    PolicyRule,
    ToolVersionRecord,
)
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL, requires_db

pytestmark = requires_db
SECRET = "sk-live-TOPSECRET-42"
SF = sessionmaker[Session]


def _app(fleet: InprocFleet | None = None) -> FastAPI:
    app = create_app(Settings(database_url=TEST_DB_URL), env={})  # includes the router
    if fleet is not None:
        app.state.discovery = DiscoveryService(
            app.state.session_factory, connector_factory=fleet.factory
        )
    return app


@pytest.fixture()
def fleet() -> InprocFleet:
    return InprocFleet(generate_fleet(3))


@pytest.fixture()
def client(db: SF, fleet: InprocFleet) -> Iterator[TestClient]:
    del db  # requested for per-test row cleanup
    with TestClient(_app(fleet)) as c:
        yield c


def _create_inproc(client: TestClient, fleet: InprocFleet, name: str) -> dict[str, object]:
    r = client.post(
        "/api/v1/servers",
        json={"name": name, "transport": "streamable-http", "endpoint": fleet.endpoint(name)},
    )
    assert r.status_code == 201, r.text
    body: dict[str, object] = r.json()
    return body


def test_create_and_list_wire_shape(client: TestClient, fleet: InprocFleet) -> None:
    body = _create_inproc(client, fleet, "github")
    assert set(body) == {
        "id",
        "name",
        "transport",
        "endpoint",
        "enabled",
        "status",
        "version",
        "lastDiscoveredAt",
        "lastHealthAt",
        "lastErrorKind",
        "lastErrorAt",
        "lastErrorMessage",
        "toolCount",
        "envNames",
    }
    assert body["status"] == "unknown" and body["toolCount"] == 0
    # Never failed -> the last-error triple is null (camelCase wire names).
    assert body["lastErrorKind"] is None
    assert body["lastErrorAt"] is None
    assert body["lastErrorMessage"] is None
    listed = client.get("/api/v1/servers").json()
    assert [s["name"] for s in listed] == ["github"]
    assert listed[0]["lastErrorKind"] is None
    assert client.get(f"/api/v1/servers/{body['id']}").json()["id"] == body["id"]
    assert client.get("/api/v1/servers/nope").status_code == 404


def test_env_is_write_only(client: TestClient) -> None:
    r = client.post(
        "/api/v1/servers",
        json={
            "name": "gh",
            "transport": "stdio",
            "command": ["npx", "gh-mcp"],
            "env": {"GITHUB_TOKEN": SECRET},
        },
    )
    assert r.status_code == 201
    assert r.json()["envNames"] == ["GITHUB_TOKEN"]
    assert SECRET not in r.text
    assert SECRET not in client.get("/api/v1/servers").text


@pytest.mark.parametrize(
    ("payload", "code", "detail"),
    [
        (
            {"name": "a", "transport": "streamable-http", "endpoint": f"http://u:{SECRET}@h/mcp"},
            400,
            "endpoint URL must not contain credentials",
        ),
        (
            {"name": "a", "transport": "sse", "endpoint": "file:///etc/passwd"},
            400,
            "endpoint URL must use http or https",
        ),
        (
            {"name": "a", "transport": "stdio", "endpoint": "http://h/mcp", "command": ["x"]},
            400,
            "stdio servers take a command, not an endpoint",
        ),
        ({"name": "a", "transport": "websocket", "endpoint": "http://h/mcp"}, 422, None),
    ],
)
def test_create_validation(
    client: TestClient, payload: dict[str, object], code: int, detail: str | None
) -> None:
    r = client.post("/api/v1/servers", json=payload)
    assert r.status_code == code
    if detail is not None:
        assert r.json() == {"detail": detail}
    assert SECRET not in r.text


def test_duplicate_name_conflicts(client: TestClient, fleet: InprocFleet) -> None:
    _create_inproc(client, fleet, "github")
    r = client.post(
        "/api/v1/servers",
        json={"name": "github", "transport": "streamable-http", "endpoint": "http://h/mcp"},
    )
    assert r.status_code == 409


def test_refresh_discovers_tools(client: TestClient, fleet: InprocFleet) -> None:
    sid = _create_inproc(client, fleet, "github")["id"]
    r = client.post(f"/api/v1/servers/{sid}/refresh")
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["added"]) == 12 and body["unchanged"] == 0
    assert body["server"]["status"] == "healthy" and body["server"]["toolCount"] == 12
    assert body["server"]["version"] == "1.0.0" and body["server"]["lastDiscoveredAt"]
    assert set(body) >= {"schemaChanged", "metadataChanged", "removed", "restored", "latencyMs"}
    again = client.post(f"/api/v1/servers/{sid}/refresh").json()
    assert again["added"] == [] and again["unchanged"] == 12


def test_refresh_unreachable_is_curated_502(client: TestClient, fleet: InprocFleet) -> None:
    sid = _create_inproc(client, fleet, "jenkins")["id"]
    fleet.down.add("jenkins")
    r = client.post(f"/api/v1/servers/{sid}/refresh")
    assert r.status_code == 502
    assert r.json() == {"detail": "discovery failed: server is unreachable"}
    assert client.get(f"/api/v1/servers/{sid}").json()["status"] == "offline"
    assert client.post("/api/v1/servers/missing/refresh").status_code == 404


def test_refresh_never_leaks_subprocess_stderr(db: SF, tmp_path: Path) -> None:
    del db
    script = tmp_path / "crash.py"
    script.write_text(f"import sys\nsys.stderr.write('{SECRET}\\n')\nsys.exit(1)\n")
    with TestClient(_app()) as c:  # default (real) connector factory
        sid = c.post(
            "/api/v1/servers",
            json={"name": "crashy", "transport": "stdio", "command": [sys.executable, str(script)]},
        ).json()["id"]
        r = c.post(f"/api/v1/servers/{sid}/refresh")
    assert r.status_code in (502, 504)
    assert SECRET not in r.text
    assert r.json()["detail"].startswith("discovery failed: ")


def test_refresh_real_stdio_server(db: SF) -> None:
    del db
    cmd = stdio_command_for_index(20, 13)  # notion
    with TestClient(_app()) as c:
        sid = c.post(
            "/api/v1/servers",
            json={"name": "notion", "transport": "stdio", "command": cmd, "env": stdio_env()},
        ).json()["id"]
        r = c.post(f"/api/v1/servers/{sid}/refresh")
    assert r.status_code == 200, r.text
    assert "search_pages" in r.json()["added"]


def test_import_endpoint(client: TestClient) -> None:
    r = client.post(
        "/api/v1/servers/import",
        json={
            "mcpServers": {
                "gh": {"command": "npx", "args": ["gh"], "env": {"TOKEN": SECRET}},
                "web": {"url": "https://mcp.example.com/mcp"},
                "bad": {"url": "ftp://x"},
            }
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(s["name"] for s in body["created"]) == ["gh", "web"]
    assert body["skipped"] == [{"name": "bad", "reason": "endpoint URL must use http or https"}]
    assert SECRET not in r.text
    assert client.post("/api/v1/servers/import", json={"nope": 1}).status_code == 400


def test_delete_guarded_by_policy_rules(db: SF, client: TestClient, fleet: InprocFleet) -> None:
    sid = str(_create_inproc(client, fleet, "github")["id"])
    client.post(f"/api/v1/servers/{sid}/refresh")
    with db() as s, s.begin():
        s.add(PolicyRule(agent_id="agent-1", server_id=sid))
    r = client.delete(f"/api/v1/servers/{sid}")
    assert r.status_code == 409
    assert "policy rules" in r.json()["detail"]
    with db() as s, s.begin():
        s.execute(PolicyRule.__table__.delete().where(PolicyRule.server_id == sid))
    assert client.delete(f"/api/v1/servers/{sid}").status_code == 204
    assert client.delete(f"/api/v1/servers/{sid}").status_code == 404


def test_refresh_of_disabled_server_conflicts(client: TestClient, fleet: InprocFleet) -> None:
    r = client.post(
        "/api/v1/servers",
        json={
            "name": "github",
            "transport": "streamable-http",
            "endpoint": fleet.endpoint("github"),
            "enabled": False,
        },
    )
    sid = r.json()["id"]
    resp = client.post(f"/api/v1/servers/{sid}/refresh")
    assert resp.status_code == 409 and resp.json() == {"detail": "server is disabled"}


# ------------------------------------------------- admin Test action (read-only)
def test_test_action_reports_ok_with_tool_count(client: TestClient, fleet: InprocFleet) -> None:
    sid = _create_inproc(client, fleet, "github")["id"]
    r = client.post(f"/api/v1/servers/{sid}/test")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"ok", "kind", "message", "latencyMs", "toolCount"}
    assert body["ok"] is True and body["kind"] is None and body["message"] is None
    assert body["toolCount"] == 12 and body["latencyMs"] >= 0


def test_test_action_failure_is_a_200_payload(client: TestClient, fleet: InprocFleet) -> None:
    """A dead server is an answer, not a server error: 200 + ok=false with the
    curated kind/message (never upstream text)."""
    sid = _create_inproc(client, fleet, "jenkins")["id"]
    fleet.down.add("jenkins")
    r = client.post(f"/api/v1/servers/{sid}/test")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["kind"] == "unreachable" and body["message"] == "server is unreachable"
    assert body["toolCount"] == 0


def test_test_action_unknown_server_is_404(client: TestClient) -> None:
    assert client.post("/api/v1/servers/nope/test").status_code == 404


def test_test_action_disabled_server_conflicts(client: TestClient, fleet: InprocFleet) -> None:
    """Same gate as refresh: a disabled server is never dialled, not even by Test."""
    r = client.post(
        "/api/v1/servers",
        json={
            "name": "github",
            "transport": "streamable-http",
            "endpoint": fleet.endpoint("github"),
            "enabled": False,
        },
    )
    sid = r.json()["id"]
    resp = client.post(f"/api/v1/servers/{sid}/test")
    assert resp.status_code == 409 and resp.json() == {"detail": "server is disabled"}


def _catalog_snapshot(db: SF, server_id: str) -> dict[str, Any]:
    """Everything a Test call must leave untouched: the server row (status,
    version, discovery/health/last-error stamps), the tool rows, the version
    history."""
    with db() as s:
        srv = s.get(MCPServerRecord, server_id)
        assert srv is not None
        tools = sorted(
            (
                (t.id, t.name, t.version, t.available, t.schema_hash, t.description)
                for t in s.scalars(
                    select(MCPToolRecord).where(MCPToolRecord.server_id == server_id)
                )
            ),
            key=lambda row: row[1],
        )
        versions = s.scalar(
            select(func.count(ToolVersionRecord.id))
            .join(MCPToolRecord, ToolVersionRecord.tool_id == MCPToolRecord.id)
            .where(MCPToolRecord.server_id == server_id)
        )
        return {
            "server": (
                srv.status,
                srv.server_version,
                srv.last_discovered_at,
                srv.last_health_at,
                srv.last_error_kind,
                srv.last_error_message,
                srv.last_error_at,
            ),
            "tools": tools,
            "versions": versions,
        }


def test_test_action_is_read_only_and_makes_one_attempt(db: SF, fleet: InprocFleet) -> None:
    calls: list[str] = []

    def factory(server: MCPServerRecord, target: ServerTarget) -> Connector:
        calls.append(server.name)
        made: Connector = fleet.factory(server, target)
        return made

    app = create_app(Settings(database_url=TEST_DB_URL), env={})
    app.state.discovery = DiscoveryService(app.state.session_factory, connector_factory=factory)
    with TestClient(app) as c:
        sid = str(_create_inproc(c, fleet, "github")["id"])
        assert c.post(f"/api/v1/servers/{sid}/refresh").status_code == 200
        before = _catalog_snapshot(db, sid)
        assert before["server"][0] == "healthy"  # populated by the refresh
        calls.clear()

        ok = c.post(f"/api/v1/servers/{sid}/test")
        assert ok.status_code == 200 and ok.json()["ok"] is True
        assert calls == ["github"]  # exactly one attempt, no retries
        assert _catalog_snapshot(db, sid) == before

        fleet.down.add("github")  # same server, now dead: still one attempt
        bad = c.post(f"/api/v1/servers/{sid}/test")
        assert bad.status_code == 200 and bad.json()["ok"] is False
        assert calls == ["github", "github"]
        after = _catalog_snapshot(db, sid)
        assert after == before  # no status flip, no last-error write, no tool change


def test_endpoint_query_secrets_are_redacted(client: TestClient) -> None:
    r = client.post(
        "/api/v1/servers",
        json={
            "name": "zap",
            "transport": "streamable-http",
            "endpoint": f"https://mcp.example.com/mcp?api_key={SECRET}",
        },
    )
    assert r.status_code == 201
    assert r.json()["endpoint"] == "https://mcp.example.com/mcp?redacted"
    assert SECRET not in client.get("/api/v1/servers").text


def test_delete_refused_with_execution_history(
    db: SF, client: TestClient, fleet: InprocFleet
) -> None:
    sid = str(_create_inproc(client, fleet, "github")["id"])
    with db() as s, s.begin():
        s.add(ExecutionRecord(agent_id="a", server_id=sid, outcome="ok"))
    r = client.delete(f"/api/v1/servers/{sid}")
    assert r.status_code == 409 and "execution history" in r.json()["detail"]


# ------------------------------------------- integration: UI contract #2/#4
def test_register_accepts_ui_stdio_command_alias(client: TestClient) -> None:
    r = client.post(
        "/api/v1/servers",
        json={"name": "ui-stdio", "transport": "stdio", "stdioCommand": ["python3", "-V"]},
    )
    assert r.status_code == 201, r.text


def test_patch_enables_and_disables_a_server(client: TestClient, fleet: InprocFleet) -> None:
    srv = _create_inproc(client, fleet, "github")
    r = client.patch(f"/api/v1/servers/{srv['id']}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert client.post(f"/api/v1/servers/{srv['id']}/refresh").status_code == 409  # never dialled
    r = client.patch(f"/api/v1/servers/{srv['id']}", json={"enabled": True})
    assert r.json()["enabled"] is True
    assert client.patch(f"/api/v1/servers/{srv['id']}", json={"name": "x"}).status_code == 422
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.patch(f"/api/v1/servers/{missing}", json={"enabled": True}).status_code == 404


def test_create_server_unknown_field_is_422(client: TestClient) -> None:
    """P-203: a typo such as `transprt` is refused, not silently dropped."""
    body = {"name": "typo", "transprt": "stdio", "transport": "stdio", "command": ["x"]}
    r = client.post("/api/v1/servers", json=body)
    assert r.status_code == 422
    assert client.get("/api/v1/servers").json() == []

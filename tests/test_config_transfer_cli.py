"""`python -m mcprouter.config_transfer` — the operator's export/import CLI.

The CLI is a thin shell over the same document, planner and applier the HTTP
routes use, so these tests pin the properties an operator relies on:

* the file `export` writes IS the document `GET /api/v1/config/export` returns
  (bar `exportedAt`), serialized with the same aliases;
* `import` is a dry run unless `--apply` is passed, and the dry run says so;
* a second apply reports every decision as a skip and changes nothing;
* a conflict under the default `--on-conflict abort` exits 1 and writes nothing;
* an unusable file and a database failure each name the problem in one line.

`main([...])` runs in-process, like `tests/test_config_import.py` does for the
route, and reads `MCPR_DATABASE_URL` — which conftest has already pointed at
this worker's test database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api.app import create_app
from mcprouter.config_transfer import main
from mcprouter.models import (
    ALL_METADATA,
    AgentPrincipal,
    MCPServerRecord,
    MCPToolRecord,
    PolicyRule,
    SkillSourceRecord,
)
from mcprouter.settings import Settings

from .conftest import requires_db

ADMIN = "admin_" + "e" * 40
H = {"Authorization": f"Bearer {ADMIN}"}
API = "/api/v1/config/export"
AGENT = "agent-one"
KEY_HASH = "hash" + "-value-9f2"
ENDPOINT = "https://mcp.example.test/mcp"
#: Refused at connect time; the password must never reach the FATAL line.
UNREACHABLE = "postgresql+psycopg://mcprouter:" + "hunter2" + "@127.0.0.1:1/mcprouter"

# The document an import carries: one new server with a reviewed tool, one new
# directory skill source, a tool rule and an any-rule, and the seeded principal
# exactly as it is stored (import never creates or rewrites one).
_COUNTS_CREATE = {"create": 4, "update": 0, "skip": 2, "conflict": 0}


def _server() -> dict[str, Any]:
    return {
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


def _source() -> dict[str, Any]:
    return {
        "name": "gamma-skills",
        "kind": "directory",
        "location": "/opt/skills",
        "locationRedacted": False,
        "gitRef": None,
        "enabled": True,
        "syncIntervalS": 600,
    }


def _rule(**over: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "agentId": AGENT,
        "resourceKind": "tool",
        "server": "alpha",
        "skillSource": None,
        "toolName": "search",
        "maxOperation": "read",
        "requiresApproval": False,
    }
    rule.update(over)
    return rule


def _principal() -> dict[str, Any]:
    return {"agentId": AGENT, "enabled": True, "maxTools": 8, "maxServers": None, "maxSkills": 3}


def _doc() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "exportedAt": "2026-01-02T03:04:05Z",
        "servers": [_server()],
        "skillSources": [_source()],
        "policyRules": [_rule(), _rule(server=None, toolName=None, maxOperation="write")],
        "principals": [_principal()],
    }


# ------------------------------------------------------------------- fixtures
def _write_doc(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    return path


def _seed_principal(db: sessionmaker[Session]) -> None:
    with db() as s, s.begin():
        s.add(
            AgentPrincipal(
                agent_id=AGENT,
                key_hash=KEY_HASH,
                max_tools=8,
                max_servers=None,
                max_skills=3,
            )
        )


def _seed_server(db: sessionmaker[Session], **over: Any) -> None:
    with db() as s, s.begin():
        s.add(MCPServerRecord(**{"name": "alpha", "transport": "streamable-http", **over}))


def _seed_configured(db: sessionmaker[Session]) -> None:
    """Everything the export document carries, in the target state."""
    with db() as s, s.begin():
        principal = AgentPrincipal(
            agent_id=AGENT, key_hash=KEY_HASH, max_tools=8, max_servers=None, max_skills=3
        )
        server = MCPServerRecord(name="alpha", transport="streamable-http", endpoint=ENDPOINT)
        source = SkillSourceRecord(
            name="gamma-skills", kind="directory", location="/opt/skills", sync_interval_s=600
        )
        s.add_all([principal, server, source])
        s.flush()
        s.add_all(
            [
                MCPToolRecord(
                    server_id=server.id,
                    name="search",
                    domain="catalog",
                    operation="read",
                    capabilities=["read"],
                    tags=["web"],
                    classification_reviewed=True,
                    schema_hash="h1",
                ),
                PolicyRule(
                    agent_id=AGENT, server_id=server.id, tool_name="search", max_operation="read"
                ),
            ]
        )


def _counts(db: sessionmaker[Session]) -> dict[str, int]:
    """Every app table's row count: a dry run or a no-op apply must not move it."""
    tables = [table for meta in ALL_METADATA for table in meta.tables.values()]
    with db() as s:
        return {
            table.name: s.scalar(select(func.count()).select_from(table)) or 0 for table in tables
        }


# --------------------------------------------------------------------- export
@requires_db
def test_export_writes_the_api_document_to_a_file(
    db: sessionmaker[Session],
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_configured(db)
    out = tmp_path / "config.json"
    assert main(["export", "--out", str(out)]) == 0
    assert capsys.readouterr().out == ""  # the file, not the console

    text = out.read_text(encoding="utf-8")
    written = json.loads(text)
    # The stated serialization: sorted keys, two-space indent, one final newline.
    assert text == json.dumps(written, indent=2, sort_keys=True) + "\n"
    assert written.pop("exportedAt")
    file_document = written

    client = TestClient(create_app(settings, env={"MCPR_ADMIN_TOKEN": ADMIN}))
    served = client.get(API, headers=H).json()
    assert served.pop("exportedAt")
    assert file_document == served

    # Without --out the same document goes to stdout (``exportedAt`` is the only
    # field two exports may differ in).
    assert main(["export"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed.pop("exportedAt")
    assert printed == file_document


# --------------------------------------------------------------------- import
@requires_db
def test_import_without_apply_is_a_dry_run_and_writes_nothing(
    db: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_principal(db)
    path = _write_doc(tmp_path)
    before = _counts(db)

    assert main(["import", str(path)]) == 0
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["dryRun"] is True
    assert report["counts"] == _COUNTS_CREATE
    # The default must say out loud that it wrote nothing.
    assert "dry run" in out.err and "nothing was written" in out.err
    assert _counts(db) == before


@requires_db
def test_apply_creates_what_is_missing_and_a_second_apply_is_all_skips(
    db: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_principal(db)
    path = _write_doc(tmp_path)

    assert main(["import", str(path), "--apply"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["dryRun"] is False
    assert first["counts"] == _COUNTS_CREATE
    after_first = _counts(db)
    assert [after_first["mcp_servers"], after_first["skill_sources"]] == [1, 1]
    assert after_first["policy_rules"] == 2

    assert main(["import", str(path), "--apply"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert {decision["action"] for decision in again["decisions"]} == {"skip"}
    assert _counts(db) == after_first


@requires_db
def test_a_conflict_under_abort_exits_1_and_writes_nothing(
    db: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_principal(db)
    _seed_server(db, transport="sse")  # the document says streamable-http
    path = _write_doc(tmp_path)
    before = _counts(db)

    assert main(["import", str(path), "--apply"]) == 1
    out = capsys.readouterr()
    report = json.loads(out.out)  # the report is the diagnosis, conflicts and all
    assert report["counts"]["conflict"] == 1
    assert "nothing was written" in out.err
    assert _counts(db) == before


@requires_db
def test_on_conflict_skip_writes_only_the_clean_subset(
    db: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_principal(db)
    _seed_server(db, transport="sse")
    path = _write_doc(tmp_path)

    assert main(["import", str(path), "--apply", "--on-conflict", "skip"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["onConflict"] == "skip"
    assert report["counts"]["conflict"] == 1
    with db() as s:
        server = s.scalar(select(MCPServerRecord).where(MCPServerRecord.name == "alpha"))
        assert server is not None
        assert server.transport == "sse"  # an existing object keeps its configuration
        assert s.scalar(select(SkillSourceRecord)) is not None  # the clean subset landed


# ------------------------------------------------------------------ refusals
def test_no_subcommand_prints_usage_and_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "usage:" in out.err
    assert "export" in out.err and "import" in out.err


def test_a_missing_file_exits_1_and_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "nope.json"
    assert main(["import", str(path), "--apply"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert str(path) in out.err
    assert "no such file" in out.err


@pytest.mark.parametrize(
    ("body", "names"),
    [
        ("{not json", "not JSON"),
        (json.dumps({"schemaVersion": 2}), "schemaVersion"),
    ],
    ids=["unparseable", "future-version"],
)
def test_an_unusable_file_exits_1_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str, names: str
) -> None:
    path = tmp_path / "config.json"
    path.write_text(body, encoding="utf-8")
    assert main(["import", str(path), "--apply"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    errors = [line for line in out.err.splitlines() if line.startswith("error: ")]
    assert len(errors) == 1, out.err  # one line naming the problem
    assert names in errors[0] and str(path) in errors[0]


def test_a_database_failure_is_one_fatal_line_naming_only_the_class(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As in `migrate.main`: the exception text can carry the DSN, so it never prints."""
    monkeypatch.setattr(
        Settings, "from_env", classmethod(lambda cls: Settings(database_url=UNREACHABLE))
    )
    assert main(["export"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    fatal = [line for line in out.err.splitlines() if line.startswith("FATAL: ")]
    assert len(fatal) == 1, out.err  # one line, whatever else reached stderr
    assert "OperationalError" in fatal[0]
    assert "hunter2" not in out.err and "127.0.0.1" not in out.err

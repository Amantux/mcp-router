"""GET /api/v1/config/export — the versioned, secret-free config document.

The export is an ALLOWLIST, so these tests fail CLOSED: a new field must be added
to `ALLOWED` (which also fails on a silent removal), and no credential, row id or
key hash may appear anywhere in the response text — not just in the fields it is
supposed to avoid. The pure `redact_command` cases need no database; the rest
carry `requires_db`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api.app import create_app
from mcprouter.config_transfer import REDACTED, redact_command
from mcprouter.discovery.credentials import set_env
from mcprouter.models import (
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
PATH = "/api/v1/config/export"

# Every value below is a credential the document must never echo. They are
# assembled from parts so this file holds no contiguous token-shaped literal.
ENV_VALUE = "env" + "-value-9f2"
KEY_HASH = "hash" + "-value-9f2"
QUERY_VALUE = "query" + "-value-9f2"
USERINFO_VALUE = "userinfo" + "-value-9f2"
STDIO_VALUE = "stdio" + "-value-9f2"
GIT_VALUE = "git" + "-value-9f2"
TOKEN_VALUE = "sk-" + "live9f2c4a1b6d8e0f3a5c7"

#: Every key path the document has. Equality (not a subset check) on purpose:
#: an added field fails until it is reviewed and listed here.
ALLOWED = frozenset(
    {
        "schemaVersion",
        "exportedAt",
        "servers",
        "servers[].name",
        "servers[].transport",
        "servers[].endpoint",
        "servers[].endpointRedacted",
        "servers[].stdioCommand",
        "servers[].commandRedacted",
        "servers[].enabled",
        "servers[].envNames",
        "servers[].reviewedTools",
        "servers[].reviewedTools[].name",
        "servers[].reviewedTools[].domain",
        "servers[].reviewedTools[].operation",
        "servers[].reviewedTools[].capabilities",
        "servers[].reviewedTools[].tags",
        "skillSources",
        "skillSources[].name",
        "skillSources[].kind",
        "skillSources[].location",
        "skillSources[].locationRedacted",
        "skillSources[].gitRef",
        "skillSources[].enabled",
        "skillSources[].syncIntervalS",
        "policyRules",
        "policyRules[].agentId",
        "policyRules[].resourceKind",
        "policyRules[].server",
        "policyRules[].skillSource",
        "policyRules[].toolName",
        "policyRules[].maxOperation",
        "policyRules[].requiresApproval",
        "principals",
        "principals[].agentId",
        "principals[].enabled",
        "principals[].maxTools",
        "principals[].maxServers",
        "principals[].maxSkills",
    }
)


def _paths(node: Any, prefix: str = "") -> Iterator[str]:
    """Every key path of a JSON value; array elements share the `[]` suffix."""
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            yield path
            yield from _paths(value, path)
    elif isinstance(node, list):
        for item in node:
            yield from _paths(item, f"{prefix}[]")


@pytest.fixture()
def client(db: sessionmaker[Session], settings: Settings) -> Iterator[TestClient]:
    """The real app (migrations included) with an admin token configured."""
    yield TestClient(create_app(settings, env={"MCPR_ADMIN_TOKEN": ADMIN}))


@pytest.fixture()
def seeded(db: sessionmaker[Session]) -> dict[str, str]:
    """Everything the document carries, each part holding a credential-shaped
    value: an http endpoint with userinfo + a query token, a stdio command with a
    `--token` argument, an env credential, a git source with userinfo, a reviewed
    and an unreviewed tool, a tool rule, a skill rule and one principal."""
    with db() as s, s.begin():
        http = MCPServerRecord(
            name="alpha-http",
            transport="streamable-http",
            endpoint=f"https://user:{USERINFO_VALUE}@mcp.example.test/stream?api_key={QUERY_VALUE}",
        )
        stdio = MCPServerRecord(
            name="beta-stdio",
            transport="stdio",
            stdio_command=["node", "srv.js", "--token", STDIO_VALUE, TOKEN_VALUE],
        )
        source = SkillSourceRecord(
            name="gamma-skills",
            kind="git",
            location=f"https://user:{GIT_VALUE}@git.example.test/skills.git",
            git_ref="main",
            sync_interval_s=600,
        )
        principal = AgentPrincipal(
            agent_id="agent-one", key_hash=KEY_HASH, max_tools=5, max_servers=2, max_skills=1
        )
        s.add_all([http, stdio, source, principal])
        s.flush()
        set_env(s, http.id, {"API_TOKEN": ENV_VALUE})
        s.add_all(
            [
                MCPToolRecord(
                    server_id=http.id,
                    name="search",
                    domain="catalog",
                    operation="read",
                    capabilities=["read"],
                    tags=["web"],
                    classification_reviewed=True,
                    schema_hash="h1",
                ),
                MCPToolRecord(server_id=http.id, name="unreviewed", schema_hash="h2"),
                PolicyRule(
                    agent_id="agent-one",
                    server_id=http.id,
                    tool_name="search",
                    max_operation="read",
                ),
                PolicyRule(
                    agent_id="agent-one",
                    server_id=source.id,
                    resource_kind="skill",
                    tool_name="*",
                    max_operation="execute",
                ),
            ]
        )
        return {"http": http.id, "stdio": stdio.id, "source": source.id, "agent": principal.id}


@requires_db
def test_export_echoes_no_credential_or_id(client: TestClient, seeded: dict[str, str]) -> None:
    r = client.get(PATH, headers=H)
    assert r.status_code == 200, r.text
    for leaked in (
        ENV_VALUE,
        KEY_HASH,
        QUERY_VALUE,
        USERINFO_VALUE,
        STDIO_VALUE,
        GIT_VALUE,
        TOKEN_VALUE,
        *seeded.values(),  # row ids never leave the database either
    ):
        assert leaked not in r.text, leaked

    body = r.json()
    servers = {srv["name"]: srv for srv in body["servers"]}
    assert servers["alpha-http"]["endpoint"] == "https://mcp.example.test/stream?redacted"
    assert servers["alpha-http"]["endpointRedacted"] is True
    assert servers["alpha-http"]["stdioCommand"] is None
    assert servers["alpha-http"]["envNames"] == ["API_TOKEN"]
    # Reviewed tools only, and no schema/description/stat fields.
    assert [t["name"] for t in servers["alpha-http"]["reviewedTools"]] == ["search"]
    assert servers["beta-stdio"]["endpoint"] is None
    # The credential flag, its value and the token-shaped argument are withheld;
    # positions are kept so an importer sees what it must re-supply.
    assert servers["beta-stdio"]["stdioCommand"] == ["node", "srv.js", REDACTED, REDACTED, REDACTED]
    assert servers["beta-stdio"]["commandRedacted"] is True

    source = body["skillSources"][0]
    assert source["location"] == "https://git.example.test/skills.git"
    assert source["locationRedacted"] is True

    rules = {(r["agentId"], r["resourceKind"]): r for r in body["policyRules"]}
    assert rules[("agent-one", "tool")]["server"] == "alpha-http"
    assert rules[("agent-one", "tool")]["skillSource"] is None
    assert rules[("agent-one", "skill")]["skillSource"] == "gamma-skills"
    assert rules[("agent-one", "skill")]["server"] is None

    assert body["principals"] == [
        {
            "agentId": "agent-one",
            "enabled": True,
            "maxTools": 5,
            "maxServers": 2,
            "maxSkills": 1,
        }
    ]


@requires_db
def test_document_key_paths_are_the_frozen_allowlist(
    client: TestClient, seeded: dict[str, str]
) -> None:
    body = client.get(PATH, headers=H).json()
    paths = set(_paths(body))
    assert paths - ALLOWED == set(), f"new fields: {sorted(paths - ALLOWED)}"
    assert ALLOWED - paths == set(), f"fields no longer emitted: {sorted(ALLOWED - paths)}"


@requires_db
def test_two_exports_differ_only_in_exported_at(client: TestClient, seeded: dict[str, str]) -> None:
    first = client.get(PATH, headers=H).json()
    second = client.get(PATH, headers=H).json()
    assert first.pop("exportedAt") and second.pop("exportedAt")
    assert first == second


@requires_db
def test_rule_with_a_dangling_target_is_not_widened_to_any(
    client: TestClient, db: sessionmaker[Session]
) -> None:
    """A rule pointing at a deleted server matches nothing here; exporting it
    with a null target would grant every server on import."""
    with db() as s, s.begin():
        s.add(PolicyRule(agent_id="agent-two", server_id="no-such-server", tool_name="x"))
        s.add(PolicyRule(agent_id="agent-two", server_id=None, tool_name="*"))
    rules = client.get(PATH, headers=H).json()["policyRules"]
    assert [r["toolName"] for r in rules] == ["*"]  # only the deliberate any-rule
    assert rules[0]["server"] is None and rules[0]["skillSource"] is None


@requires_db
def test_export_needs_the_admin_token(client: TestClient) -> None:
    assert client.get(PATH).status_code == 401
    assert client.get(PATH, headers=H).status_code == 200


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        # The flag and the value that follows it.
        (["node", "srv.js", "--token", "abc123value"], ["node", "srv.js", REDACTED, REDACTED]),
        # Every credential-shaped flag spelling, inline value form too.
        (["--api-key", "abc", "--client-secret=abc"], [REDACTED, REDACTED, REDACTED]),
        (["-password", "abc", "--apiKey", "abc"], [REDACTED, REDACTED, REDACTED, REDACTED]),
        # A NAME=value assignment whose name says it is a credential.
        (["GITHUB_TOKEN=abc"], [REDACTED]),
        # Token-shaped literals anywhere in an element.
        (["--header", f"Bearer {TOKEN_VALUE}"], ["--header", REDACTED]),
        (["gh" + "p_9f2c4a1b6d8e0f3a5c7"], [REDACTED]),
        # Ordinary arguments are left alone.
        (["node", "srv.js", "--stdio", "--verbose"], ["node", "srv.js", "--stdio", "--verbose"]),
        (["monkey", "keys.json", "sklearn"], ["monkey", "keys.json", "sklearn"]),
        # Nothing to redact: the flag is untouched, and None stays None.
        ([], []),
    ],
)
def test_redact_command_withholds_credential_shaped_elements(
    argv: list[str], expected: list[str]
) -> None:
    redacted, withheld = redact_command(list(argv))
    assert redacted == expected
    # The flag reports whether anything was withheld from the command.
    assert withheld == (redacted != argv)


def test_redact_command_passes_none_through() -> None:
    assert redact_command(None) == (None, False)

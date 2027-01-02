"""Connector layer: real SDK round-trips over in-process, stdio and HTTP, plus
curated-error and point-of-use URL validation guards."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from mcp import MCPError
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp.server import Server
from mcp.server.mcpserver import MCPServer
from mcp.types import ListToolsResult, PaginatedRequestParams, Tool
from testbed.fleet import generate_fleet
from testbed.harness import dead_port, http_fleet, sse_server, stdio_command_for_index, stdio_env
from testbed.servers import build_server

from mcprouter.mcpclient import (
    Connector,
    ConnectorError,
    ConnectorTimeoutError,
    InvalidTargetError,
    NotConnectedError,
    ProtocolFailureError,
    ServerTarget,
    ServerUnreachableError,
    SpawnFailedError,
    validate_http_url,
)
from mcprouter.mcpclient import connector as connector_mod


# ------------------------------------------------------------ URL validation
@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/mcp",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pw@example.com/mcp",
        "http://token@example.com/mcp",
        "http:///nohost",
        "http://example.com:99999/mcp",
        "http://example.com/mcp\r\nX-Injected: 1",
        " http://example.com/mcp",
    ],
)
def test_validate_http_url_rejects(url: str) -> None:
    with pytest.raises(InvalidTargetError):
        validate_http_url(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8600/x/mcp", "https://mcp.example.com/mcp"])
def test_validate_http_url_accepts(url: str) -> None:
    assert validate_http_url(url) == url


def test_connector_validates_url_at_point_of_use() -> None:
    """A target built WITHOUT going through the API (e.g. a DB row written by a
    seed script) is still refused before any I/O."""
    target = ServerTarget(transport="streamable-http", endpoint="http://admin:pw@10.0.0.1/mcp")
    with pytest.raises(InvalidTargetError) as ei:
        Connector(target)
    assert "pw" not in ei.value.message


def test_stdio_target_requires_command() -> None:
    with pytest.raises(InvalidTargetError):
        Connector(ServerTarget(transport="stdio", command=()))


def test_target_repr_hides_env() -> None:
    t = ServerTarget(transport="stdio", command=("x",), env={"API_KEY": "sk-live-SECRET"})
    assert "sk-live-SECRET" not in repr(t)


# ------------------------------------------------------------- round trips
async def test_inprocess_list_and_call() -> None:
    spec = generate_fleet(3)[0]  # github
    async with Connector(build_server(spec)) as c:
        info = await c.initialize()
        assert info.name == "github"
        assert info.version == "1.0.0"
        tools = await c.list_tools()
        assert [t.name for t in tools] == [t.name for t in spec.tools]
        search = next(t for t in tools if t.name == "search_issues")
        assert search.input_schema == spec.tool("search_issues").input_schema()
        assert search.annotations == {"readOnlyHint": True, "destructiveHint": False}
        res = await c.call_tool("search_issues", {"query": "bug"})
        assert not res.is_error
        assert '"ok": true' in res.content[0]["text"]


async def test_stdio_round_trip() -> None:
    cmd = stdio_command_for_index(20, 8)  # "files"
    target = ServerTarget(transport="stdio", command=tuple(cmd), env=stdio_env())
    async with Connector(target, connect_timeout_s=30) as c:
        info = await c.initialize()
        assert info.name == "files"
        names = {t.name for t in await c.list_tools()}
        assert {"read_file", "write_file"} <= names


async def test_streamable_http_round_trip() -> None:
    with http_fleet(2) as urls:
        target = ServerTarget(transport="streamable-http", endpoint=urls["jenkins"])
        async with Connector(target) as c:
            assert (await c.initialize()).name == "jenkins"
            assert "trigger_build" in {t.name for t in await c.list_tools()}
            res = await c.call_tool("list_runners", {})
            assert not res.is_error


async def test_legacy_sse_round_trip() -> None:
    with sse_server(generate_fleet(2)[1]) as url:
        async with Connector(
            ServerTarget(transport="sse", endpoint=url), connect_timeout_s=10
        ) as c:
            assert (await c.initialize()).name == "jenkins"
            assert len(await c.list_tools()) == 10


# ------------------------------------------------------------ curated errors
async def test_unreachable_http_is_curated() -> None:
    target = ServerTarget(
        transport="streamable-http", endpoint=f"http://127.0.0.1:{dead_port()}/mcp"
    )
    with pytest.raises(ServerUnreachableError) as ei:
        await Connector(target, connect_timeout_s=5).connect()
    assert ei.value.message == "server is unreachable"


async def test_missing_stdio_command_is_curated() -> None:
    target = ServerTarget(transport="stdio", command=("definitely-not-a-real-binary-xyz",))
    with pytest.raises(SpawnFailedError) as ei:
        await Connector(target).connect()
    assert "definitely-not" not in ei.value.message


async def test_stdio_stderr_never_leaks(tmp_path: Path) -> None:
    """A crashing server that prints a secret to stderr: the error we raise is
    a fixed curated message with no trace of the stderr text."""
    script = tmp_path / "crash.py"
    script.write_text("import sys\nsys.stderr.write('DB_PASSWORD=hunter2\\n')\nsys.exit(3)\n")
    target = ServerTarget(transport="stdio", command=(sys.executable, str(script)))
    with pytest.raises(ConnectorError) as ei:
        await Connector(target, connect_timeout_s=10).connect()
    assert "hunter2" not in ei.value.message
    assert "hunter2" not in str(ei.value)
    assert ei.value.kind in {"unreachable", "protocol"}


async def test_stdio_stderr_is_discarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Subprocess stderr goes to devnull, not to our process's stderr (where
    log shippers would collect it). The SDK default is ``sys.stderr``."""
    seen: list[object] = []
    real = connector_mod.stdio_client

    def spy(params: Any, errlog: Any = sys.stderr) -> Any:
        seen.append(errlog)
        return real(params, errlog=errlog)

    monkeypatch.setattr(connector_mod, "stdio_client", spy)
    target = ServerTarget(
        transport="stdio", command=tuple(stdio_command_for_index(1, 0)), env=stdio_env()
    )
    async with Connector(target, connect_timeout_s=30):
        pass
    assert len(seen) == 1
    assert getattr(seen[0], "name", None) == os.devnull


async def test_upstream_mcp_error_text_is_not_echoed() -> None:
    """A server's JSON-RPC error message is upstream text (it can echo a DSN);
    only the numeric code survives curation."""
    srv = MCPServer("leaky", version="1")

    @srv.tool(name="boom", description="fails")
    def boom() -> str:
        raise MCPError(-32603, "connect failed: postgres://app:S3CRET@db:5432/prod")

    async with Connector(srv) as c:
        with pytest.raises(ProtocolFailureError) as ei:
            await c.call_tool("boom", {})
    assert "S3CRET" not in ei.value.message
    assert ei.value.message == "server returned an MCP error (code -32603)"


async def test_hung_server_times_out(tmp_path: Path) -> None:
    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(60)\n")
    target = ServerTarget(transport="stdio", command=(sys.executable, str(script)))
    with pytest.raises(ConnectorTimeoutError):
        await Connector(target, connect_timeout_s=1).connect()


async def test_calls_before_connect_are_refused() -> None:
    c = Connector(build_server(generate_fleet(1)[0]))
    with pytest.raises(NotConnectedError):
        await c.list_tools()


def _paging_server(next_cursor: Callable[[str | None], str | None]) -> Server[Any]:
    """Low-level server whose tools/list pagination we control."""

    async def on_list_tools(ctx: Any, params: PaginatedRequestParams | None) -> ListToolsResult:
        cur = params.cursor if params else None
        tool = Tool(name=f"t_{cur or 'start'}", input_schema={"type": "object"})
        return ListToolsResult(tools=[tool], next_cursor=next_cursor(cur))

    return Server("pager", on_list_tools=on_list_tools)


async def test_pagination_cycle_fails_instead_of_partial_listing() -> None:
    srv = _paging_server(lambda cur: {"A": "B", "B": "A"}.get(cur or "", "A"))
    async with Connector(srv) as c:
        with pytest.raises(ProtocolFailureError, match="pagination cursor"):
            await c.list_tools()


async def test_endless_pagination_fails_instead_of_partial_listing() -> None:
    srv = _paging_server(lambda cur: str(int(cur or "0") + 1))
    async with Connector(srv) as c:
        with pytest.raises(ProtocolFailureError, match="without end"):
            await c.list_tools()


async def test_finite_pagination_collects_every_page() -> None:
    srv = _paging_server(lambda cur: None if cur == "3" else str(int(cur or "0") + 1))
    async with Connector(srv) as c:
        assert [t.name for t in await c.list_tools()] == ["t_start", "t_1", "t_2", "t_3"]


async def test_outer_cancel_during_connect_leaves_scopes_intact(tmp_path: Path) -> None:
    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(60)\n")
    c = Connector(
        ServerTarget(transport="stdio", command=(sys.executable, str(script))),
        connect_timeout_s=30,
    )
    with anyio.move_on_after(0.5) as scope:
        await c.connect()
    assert scope.cancelled_caught
    # The scope stack must be usable afterwards (a corrupted stack raises here).
    with anyio.move_on_after(0.1):
        await anyio.sleep(1)
    async with Connector(build_server(generate_fleet(1)[0])) as ok:
        assert (await ok.initialize()).name == "github"


# --------------------------------------------------- stdio child environment
# Pinned-SDK fact (mcp 2.3.0, verified by the probe test below): a non-None
# ``env`` is MERGED over ``get_default_environment()`` (HOME, LOGNAME, PATH,
# SHELL, TERM, USER); it does not replace the child environment, and
# ``env=None`` also yields only that SDK allowlist — never the router's full
# environment. The router still passes an explicit minimal base and never
# None, so the child env does not depend on SDK defaults.
_ROUTER_SECRETS = {
    "MCPR_ADMIN_TOKEN": "sentinel-admin-token-DO-NOT-LEAK",
    "MCPR_SECRETS_KEY": "sentinel-envelope-key-DO-NOT-LEAK",
    "MCPR_AGENT_KEYS": "agent:sentinel-agent-key-DO-NOT-LEAK",
    # DSN-shaped canary with no user:password pair: nothing parses this value,
    # the child env must carry neither the ``MCPR_`` key nor the canary text.
    "MCPR_DATABASE_URL": "postgresql://router@db.example.invalid:5432/mcprouter-DO-NOT-LEAK",
}
_UNRELATED_ROUTER_VAR = ("ROUTER_ONLY_SETTING", "sentinel-router-only")

_ENV_DUMP_SCRIPT = """\
import json, os, sys
open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))
sys.stdin.read()
"""

_ENV_SERVER_SCRIPT = """\
import json, os, sys
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)))

from mcp.server.mcpserver import MCPServer

srv = MCPServer("envdump", version="1")


@srv.tool(name="ping", description="ping")
def ping() -> str:
    return "pong"


srv.run("stdio")
"""


def _plant_router_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _ROUTER_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(*_UNRELATED_ROUTER_VAR)


def _assert_no_router_secrets(seen: dict[str, str]) -> None:
    assert not [k for k in seen if k.startswith("MCPR_")]
    assert _UNRELATED_ROUTER_VAR[0] not in seen
    assert "DO-NOT-LEAK" not in "\n".join(seen.values())


def _expected_child_env(*layers: dict[str, str]) -> dict[str, str]:
    """SDK default allowlist + the router's explicit base + credentials."""
    expected = {**get_default_environment(), **connector_mod._minimal_child_env()}
    for layer in layers:
        expected.update(layer)
    return expected


def _assert_child_env_is_exact(seen: dict[str, str], *layers: dict[str, str]) -> None:
    """Everything the router controls must match exactly; the only tolerated
    extra is LC_CTYPE, which CPython may add when it coerces the C locale at
    startup (the interpreter, not the router or the SDK)."""
    expected = _expected_child_env(*layers)
    assert {k: seen[k] for k in expected} == expected
    assert set(seen) - set(expected) <= {"LC_CTYPE"}


async def test_stdio_client_env_is_merged_over_sdk_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Record the pinned SDK's spawn-env semantics; the fix depends on this.

    ``stdio_client`` spawns with ``get_default_environment() | (server.env or {})``.
    A non-None env is MERGED over the SDK's fixed allowlist (HOME, LOGNAME,
    PATH, SHELL, TERM, USER), not substituted for the child's whole
    environment; ``env=None`` also yields only that allowlist, not the
    router's full environment. Verified against mcp 2.3.0.

    (CPython's C-locale coercion may add LC_CTYPE to its own environ; that is
    the interpreter, not the SDK, so it is excluded from the exact checks.)
    """
    monkeypatch.setenv("ROUTER_ENV_SENTINEL", "must-not-reach-child")
    script = tmp_path / "dump_env.py"
    script.write_text(_ENV_DUMP_SCRIPT)
    probe = {"PATH": os.environ.get("PATH", ""), "MCPR_PROBE": "1"}

    async def dump_child_env(name: str, env: dict[str, str] | None) -> dict[str, str]:
        dump = tmp_path / f"{name}.json"
        params = StdioServerParameters(
            command=sys.executable, args=[str(script), str(dump)], env=env
        )
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog):
                with anyio.fail_after(10):
                    while not dump.exists():
                        await anyio.sleep(0.02)
        data: dict[str, str] = json.loads(dump.read_text())
        return data

    merged = await dump_child_env("custom", probe)
    expected = {**get_default_environment(), **probe}
    assert {k: merged[k] for k in expected} == expected  # merge, not replace
    assert set(merged) - set(expected) <= {"LC_CTYPE"}
    assert "ROUTER_ENV_SENTINEL" not in merged

    none_env = await dump_child_env("none", None)
    assert {k: none_env[k] for k in get_default_environment()} == get_default_environment()
    assert set(none_env) - set(get_default_environment()) <= {"LC_CTYPE"}
    assert "ROUTER_ENV_SENTINEL" not in none_env  # not the router's full environ
    assert "MCPR_PROBE" not in none_env


async def test_stdio_child_env_without_credentials_has_no_router_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An empty stored env still spawns with the explicit base env (plus the
    PYTHONPATH the registering side must supply so the child can import its
    SDK), never None, and the child cannot see MCPR_* values or unrelated
    router vars."""
    _plant_router_env(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://router-only.invalid:3128")
    script = tmp_path / "env_server.py"
    script.write_text(_ENV_SERVER_SCRIPT)
    dump = tmp_path / "child_env.json"
    target = ServerTarget(
        transport="stdio", command=(sys.executable, str(script), str(dump)), env=stdio_env()
    )

    async with Connector(target, connect_timeout_s=30) as c:
        assert (await c.initialize()).name == "envdump"

    seen = json.loads(dump.read_text())
    _assert_child_env_is_exact(seen, stdio_env())
    _assert_no_router_secrets(seen)
    assert "HTTP_PROXY" not in seen  # off by default: no env_allowlist granted


async def test_stdio_child_env_with_credentials_is_base_plus_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A server with stored credentials sees exactly the minimal base (plus
    the registering side's PYTHONPATH) and those credentials — no
    MCPR_ADMIN_TOKEN, DSN password or MCPR_SECRETS_KEY."""
    _plant_router_env(monkeypatch)
    script = tmp_path / "env_server.py"
    script.write_text(_ENV_SERVER_SCRIPT)
    dump = tmp_path / "child_env.json"
    creds = {"SLACK_TOKEN": "stored-credential-visible-to-child"}
    env = {**stdio_env(), **creds}
    target = ServerTarget(
        transport="stdio", command=(sys.executable, str(script), str(dump)), env=env
    )

    async with Connector(target, connect_timeout_s=30) as c:
        assert (await c.initialize()).name == "envdump"

    seen = json.loads(dump.read_text())
    _assert_child_env_is_exact(seen, env)
    assert seen["SLACK_TOKEN"] == creds["SLACK_TOKEN"]
    _assert_no_router_secrets(seen)


async def test_stdio_child_env_env_allowlist_grants_exact_named_router_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``env_allowlist`` copies only the named router variable (here
    HTTP_PROXY) and logs the NAME, never its value."""
    _plant_router_env(monkeypatch)
    proxy = "http://proxy.invalid:3128"
    monkeypatch.setenv("HTTP_PROXY", proxy)
    caplog.set_level(logging.INFO, logger=connector_mod.log.name)
    script = tmp_path / "env_server.py"
    script.write_text(_ENV_SERVER_SCRIPT)
    dump = tmp_path / "child_env.json"
    target = ServerTarget(
        transport="stdio",
        command=(sys.executable, str(script), str(dump)),
        env=stdio_env(),
        env_allowlist=("HTTP_PROXY",),
    )

    async with Connector(target, connect_timeout_s=30) as c:
        assert (await c.initialize()).name == "envdump"

    seen = json.loads(dump.read_text())
    _assert_child_env_is_exact(seen, stdio_env(), {"HTTP_PROXY": proxy})
    assert seen["HTTP_PROXY"] == proxy
    _assert_no_router_secrets(seen)  # the allowlist grants exactly one name
    assert "HTTP_PROXY" in caplog.text
    assert proxy not in caplog.text


async def test_stdio_child_env_env_allowlist_absent_var_is_not_passed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A declared name that is unset on the router adds nothing to the child."""
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    script = tmp_path / "env_server.py"
    script.write_text(_ENV_SERVER_SCRIPT)
    dump = tmp_path / "child_env.json"
    target = ServerTarget(
        transport="stdio",
        command=(sys.executable, str(script), str(dump)),
        env=stdio_env(),
        env_allowlist=("HTTP_PROXY",),
    )

    async with Connector(target, connect_timeout_s=30) as c:
        assert (await c.initialize()).name == "envdump"

    seen = json.loads(dump.read_text())
    _assert_child_env_is_exact(seen, stdio_env())
    assert "HTTP_PROXY" not in seen


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        ("HTTP_*", "wildcards"),
        ("HTTP?PROXY", "wildcards"),
        ("AWS_[A-Z]", "wildcards"),
        ("MCPR_ADMIN_TOKEN", "MCPR_"),
        ("MCPR_SECRETS_KEY", "MCPR_"),
    ],
)
def test_env_allowlist_rejects_wildcards_and_router_namespace(entry: str, fragment: str) -> None:
    target = ServerTarget(transport="stdio", command=("x",), env_allowlist=(entry,))
    with pytest.raises(InvalidTargetError) as ei:
        Connector(target)
    assert fragment in ei.value.message


@pytest.mark.parametrize("entry", [7, None, "", "HAS-DASH", "A=B"])
def test_env_allowlist_rejects_non_names(entry: object) -> None:
    target = ServerTarget(
        transport="stdio", command=("x",), env_allowlist=cast("tuple[str, ...]", (entry,))
    )
    with pytest.raises(InvalidTargetError):
        Connector(target)

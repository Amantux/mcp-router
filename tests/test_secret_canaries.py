"""Lifecycle canaries: a registered plaintext secret reaches no sink.

Each canary drives ONE registration point from `tests/test_secret_registration.py`
through its real lifecycle and asserts a distinctive value shared with no other
test appears in none of the sinks the process can emit:

* rendered log output (stdout/stderr through the structlog pipeline, including
  tracebacks rendered by ``format_exc_info`` and the scrubber's multiline path);
* the curated error a caller receives;
* an ``ImportReport`` and the API view built from it;
* the migration CLI's stdout/stderr;
* every row of every table (the audit trail included).

Redaction happens at RENDER time: ``SecretRegistry`` is consulted per record, so
the in-memory chained exception (``__cause__``) may still hold the value. These
tests therefore assert against what could actually leak, never the raw object.

The failed-auth audit writer (idea 341) does not exist at this commit: a bad
credential is answered 401 with a curated body and nothing is persisted. The
rotation canary asserts the stronger property anyway -- no row anywhere stores
the presented key -- so the invariant holds the day an audit row is added.
"""

from __future__ import annotations

import ast
import logging
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from testbed.harness import dead_port

import mcprouter.logging as applog
from mcprouter import migrate
from mcprouter.api import deps_auth
from mcprouter.api.deps_auth import configure_security, get_principal, hash_key
from mcprouter.api.routes_policy import router as policy_router
from mcprouter.api.routes_servers import _views
from mcprouter.discovery.config_import import ImportReport, import_config
from mcprouter.discovery.credentials import get_env, set_env
from mcprouter.discovery.registry import target_for
from mcprouter.logging import REDACTED, SecretRegistry
from mcprouter.mcpclient import Connector, ConnectorError
from mcprouter.models import AgentPrincipal
from mcprouter.registry.audit import audit
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL

ADMIN = "admin_" + "s" * 40
H_ADMIN = {"Authorization": f"Bearer {ADMIN}"}

#: Distinctive, >= SecretRegistry._MIN_SECRET_LEN, and unique per canary so a
#: leak names its own source.
CONNECT_CANARY = "canary-connect-env-0123456789abcdef"
IMPORT_CANARY = "canary-import-env-0123456789abcdef"
CLI_CANARY = "canary-cli-seed-env-0123456789abcdef"
DSN_CANARY = "canary-dsn-password-0123456789ab"

#: A child that echoes its credential to stdout: the SDK's stdio parser logs the
#: pydantic failure WITH a traceback, whose ``input_value=...`` carries the value.
LEAKY_CHILD = "import os, sys\nprint(os.environ['TOKEN'], flush=True)\nsys.exit(3)\n"

CANARIES = (CONNECT_CANARY, IMPORT_CANARY, CLI_CANARY, DSN_CANARY)


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture()
def logs(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> pytest.CaptureFixture[str]:
    """Install a fresh registry and the REAL logging pipeline over it.

    ``configure_logging`` closes over the registry object it is handed, so the
    fresh registry must be installed first; every registration point late-binds
    ``applog.secret_registry`` and therefore registers into this same instance.
    """
    monkeypatch.setattr(applog, "secret_registry", SecretRegistry())
    applog.configure_logging(Settings(database_url=TEST_DB_URL, log_format="console"))
    return capsys


def _clean(haystack: str, *canaries: str) -> None:
    for canary in canaries:
        assert canary not in haystack, f"canary leaked into a sink: {canary[:8]}..."


def _rows_containing(engine: Engine, needle: str) -> list[str]:
    """`table.column` of every column whose TEXT form contains `needle`."""
    found: list[str] = []
    inspector = inspect(engine)
    with engine.connect() as conn:
        for table in inspector.get_table_names():
            for column in inspector.get_columns(table):
                name = column["name"]
                query = text(
                    f'SELECT count(*) FROM "{table}" WHERE CAST("{name}" AS TEXT) LIKE :needle'
                )
                count: int = conn.execute(query, {"needle": f"%{needle}%"}).scalar_one()
                if count:
                    found.append(f"{table}.{name}")
    return found


def _assert_min_length() -> None:
    """A canary below the registry's floor would silently never be redacted."""
    from mcprouter.logging import _MIN_SECRET_LEN

    assert all(len(c) >= _MIN_SECRET_LEN for c in CANARIES)


@pytest.mark.db
def test_the_row_scan_finds_a_value_that_is_really_stored(
    sec_db: sessionmaker[Session],
) -> None:
    """The negative row assertions below are only meaningful if the scan sees."""
    engine = sec_db.kw["bind"]
    probe = "rowscan-probe-agent"
    with sec_db() as session:
        row = AgentPrincipal(agent_id=probe, key_hash=hash_key(probe))
        session.add(row)
        session.commit()
        try:
            assert "agent_principals.agent_id" in _rows_containing(engine, probe)
        finally:
            session.delete(row)
            session.commit()
    assert _rows_containing(engine, probe) == []


# ------------------------------------------------------------------ (a) connect
@pytest.mark.db
async def test_connect_failure_never_renders_the_env_value(
    logs: pytest.CaptureFixture[str], sec_db: sessionmaker[Session]
) -> None:
    _assert_min_length()
    document = {
        "mcpServers": {
            "leaky": {
                "command": sys.executable,
                "args": ["-c", LEAKY_CHILD],
            }
        }
    }
    with sec_db() as session:
        report = import_config(session, document)
        session.commit()
        assert [r.name for r in report.created] == ["leaky"]
        # The credential point, not config import: the env value enters through
        # credential storage and is read back into the connection target.
        server = report.created[0]
        set_env(session, server.id, {"TOKEN": CONNECT_CANARY})
        session.commit()
        target = target_for(session, server)

    with pytest.raises(ConnectorError) as raised:
        await Connector(target, connect_timeout_s=20).connect()

    # The caller-facing error is curated (fixed words, no upstream text).
    error = raised.value
    _clean(error.message, CONNECT_CANARY)
    _clean(str(error), CONNECT_CANARY)
    assert error.kind in {"unreachable", "protocol"}

    # A caller that logs the failure renders the chained traceback too.
    probe = logging.getLogger("mcprouter.probe")
    try:
        raise error
    except ConnectorError:
        probe.exception("connect failed")

    captured = logs.readouterr()
    # Non-vacuous: the SDK really did render the leaky traceback (its pydantic
    # error embeds the child's stdout) through the multiline scrubber path, and
    # the value that would have leaked rendered as ``[REDACTED]``.
    assert "parse JSONRPC message" in captured.err
    assert f"input_value='{REDACTED}'" in captured.err
    _clean(captured.out + captured.err, CONNECT_CANARY)


# ----------------------------------------------------- (b) rotation + failed auth
@pytest.fixture()
def gateway_client(sec_db: sessionmaker[Session]) -> Iterator[TestClient]:
    """The real auth path (``resolve_principal``) + the real policy router."""
    deps_auth._reset_dev_warning_for_tests()
    app = FastAPI()
    app.state.settings = Settings(database_url=TEST_DB_URL)
    app.state.engine = sec_db.kw["bind"]
    app.state.session_factory = sec_db
    configure_security(app, {"MCPR_ADMIN_TOKEN": ADMIN})
    app.include_router(policy_router)

    @app.get("/whoami")
    def whoami(principal: AgentPrincipal = Depends(get_principal)) -> dict[str, str]:
        return {"agent": principal.agent_id}

    yield TestClient(app)


@pytest.mark.db
def test_rotated_key_and_failed_auth_store_only_the_hash(
    logs: pytest.CaptureFixture[str],
    gateway_client: TestClient,
    sec_db: sessionmaker[Session],
) -> None:
    _assert_min_length()
    created = gateway_client.post("/api/v1/principals", json={"agentId": "canary"}, headers=H_ADMIN)
    assert created.status_code == 201
    principal_id = created.json()["id"]
    retired = created.json()["apiKey"]
    assert len(retired) >= 8

    rotated = gateway_client.post(f"/api/v1/principals/{principal_id}/rotate-key", headers=H_ADMIN)
    assert rotated.status_code == 200
    current = rotated.json()["apiKey"]
    assert current != retired

    # The retired key is a credential the process has seen: presenting it must
    # be a curated 401 with no echo of the secret.
    stale = gateway_client.get("/whoami", headers={"Authorization": f"Bearer {retired}"})
    assert stale.status_code == 401
    _clean(stale.text, retired, current)
    # The rotated-in key still authenticates (rotation is not a lockout).
    assert (
        gateway_client.get("/whoami", headers={"Authorization": f"Bearer {current}"}).status_code
        == 200
    )

    # Secondary layer only (the primary defense is hash-only storage, asserted
    # below): audit lines also pass through the live scrubber, so a call site
    # that did echo a key would still render ``[REDACTED]``.
    audit("canary.probe", agent="canary", presented=current)

    captured = logs.readouterr()
    _clean(captured.out + captured.err, retired, current)
    assert "canary.probe" in captured.err
    assert f"presented='{REDACTED}'" in captured.err

    # Audit rows: no row in any table holds either plaintext. The only stored
    # reference to the live key is its hash (env-configured keys and rotation
    # both persist the hash only), so a future failed-auth audit row recording a
    # prefix must never record the presented secret itself.
    engine = sec_db.kw["bind"]
    assert _rows_containing(engine, retired) == []
    assert _rows_containing(engine, current) == []
    with sec_db() as session:
        stored = session.get(AgentPrincipal, principal_id)
        assert stored is not None
        assert stored.key_hash == hash_key(current)
        assert stored.key_hash not in (retired, current)


# ------------------------------------------------------------------- (c) import
@pytest.mark.db
def test_config_import_never_echoes_env_values(
    logs: pytest.CaptureFixture[str], sec_db: sessionmaker[Session]
) -> None:
    _assert_min_length()
    document = {
        "mcpServers": {
            "canary-import": {
                "command": "npx",
                "args": ["-y", "gh-mcp"],
                "env": {"GITHUB_TOKEN": IMPORT_CANARY},
            }
        }
    }
    with sec_db() as session:
        report: ImportReport = import_config(session, document)
        session.commit()
        assert [r.name for r in report.created] == ["canary-import"]
        # The value really was carried (and persisted); only its echo is banned.
        assert get_env(session, report.created[0].id) == {"GITHUB_TOKEN": IMPORT_CANARY}
        view = _views(session, report.created)[0]
        assert view.env_names == ["GITHUB_TOKEN"]

    surfaces = [
        repr(report),
        str(report),
        repr(report.created),
        repr(report.skipped),
        view.model_dump_json(),
        *(dict(record.__dict__).__repr__() for record in report.created),
    ]
    _clean("\n".join(surfaces), IMPORT_CANARY)

    captured = logs.readouterr()
    _clean(captured.out + captured.err, IMPORT_CANARY)


# ---------------------------------------------------------------------- (d) CLI
@pytest.mark.db
def test_migration_cli_read_only_paths_stay_clean_of_seeded_canaries(
    logs: pytest.CaptureFixture[str],
    sec_db: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI never reads credential env values: a seeded DB proves it."""
    _assert_min_length()
    with sec_db() as session:
        report = import_config(
            session,
            {
                "mcpServers": {
                    "canary-cli": {
                        "command": "npx",
                        "env": {"SERVICE_TOKEN": CLI_CANARY},
                    }
                }
            },
        )
        session.commit()
        assert [r.name for r in report.created] == ["canary-cli"]

    monkeypatch.setenv("MCPR_DATABASE_URL", TEST_DB_URL)
    assert migrate.main(["current"]) == 0
    assert migrate.main(["heads"]) == 0

    captured = logs.readouterr()
    # Non-vacuous: the read-only paths really printed the revisions.
    assert migrate.head_revision() in captured.out
    _clean(captured.out + captured.err, CLI_CANARY)


def test_migration_cli_driver_failure_never_echoes_a_dsn_canary(
    logs: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_min_length()
    dsn = f"postgresql+psycopg://mcprouter:{DSN_CANARY}@127.0.0.1:{dead_port()}/mcprouter"
    monkeypatch.setenv("MCPR_DATABASE_URL", dsn)
    assert migrate.main(["upgrade"]) == 1

    captured = logs.readouterr()
    # The entrypoint contract: a FATAL line, and only the exception class name.
    assert "FATAL: database error during migration" in captured.err
    _clean(captured.out + captured.err, DSN_CANARY)


# ------------------------------------------------- registration-point inventory
SRC = Path(__file__).resolve().parents[1] / "src" / "mcprouter"


@dataclass(frozen=True)
class SecretPoint:
    """One place plaintext enters the process, and the function that registers."""

    name: str
    path: str  # relative to src/mcprouter
    entry: str  # function through which the plaintext enters
    what: str


# The inventory: every secret-bearing entry point exactly once. Adding a
# registration point means adding its row here (the coverage test fails
# otherwise), so a new source cannot be missed and none is claimed twice.
SECRET_POINTS = (
    SecretPoint(
        "credentials.write", "discovery/credentials.py", "set_env", "env values of a stdio server"
    ),
    SecretPoint(
        "credentials.read",
        "discovery/credentials.py",
        "get_env",
        "env values read back after a restart (self-heal)",
    ),
    SecretPoint(
        "agent-key.create",
        "api/routes_policy.py",
        "create_principal",
        "the plaintext agent key issuance returns",
    ),
    SecretPoint(
        "agent-key.rotate",
        "api/routes_policy.py",
        "rotate_key",
        "the plaintext agent key rotation returns",
    ),
    SecretPoint(
        "config-import.parse",
        "discovery/config_import.py",
        "parse_mcp_servers_config",
        "env values in an untrusted config document",
    ),
    SecretPoint(
        "config-import.persist",
        "discovery/config_import.py",
        "import_config",
        "the same document on the persistence path",
    ),
)

#: The functions that call ``secret_registry.register`` today, each exactly once.
REGISTRATION_SITES = (
    "api/routes_policy.py::_issue_agent_key",
    "discovery/config_import.py::_parse_entry",
    "discovery/credentials.py::_register_values",
)


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def _call_name(node: ast.AST) -> str:
    """The called function's last name component (``a.b.f`` -> ``f``)."""
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_secret_register(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
        "secret_registry.register"
    )


def _calls_in(node: ast.AST) -> set[str]:
    called: set[str] = set()
    for sub in ast.walk(node):
        name = _call_name(sub)
        if name:
            called.add(name)
    return called


def _min_line(node: ast.AST, wanted: Callable[[ast.AST], bool]) -> int:
    """Lowest source line of a matching node (fails if the guard sees nothing)."""
    lines = [
        sub.lineno for sub in ast.walk(node) if isinstance(sub, ast.expr | ast.stmt) and wanted(sub)
    ]
    assert lines, "no matching node found"
    return min(lines)


def _registration_sites(tree: ast.Module, rel: str) -> list[str]:
    """`file::function` for every secret registration, in source order."""
    sites: list[str] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if _is_secret_register(node):
            sites.append(f"{rel}::{function}")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return sites


def _registration_reachers(tree: ast.Module) -> set[str]:
    """Functions that (transitively) reach a secret registration."""
    functions = _functions(tree)
    reaching = {
        name
        for name, node in functions.items()
        if any(_is_secret_register(sub) for sub in ast.walk(node))
    }
    changed = True
    while changed:
        changed = False
        for name, node in functions.items():
            if name not in reaching and _calls_in(node) & reaching:
                reaching.add(name)
                changed = True
    return reaching


def _parse(rel: str) -> ast.Module:
    return ast.parse((SRC / rel).read_text())


def test_secret_inventory_covers_every_registration_point_once() -> None:
    # Every secret-bearing entry point is listed exactly once.
    names = [point.name for point in SECRET_POINTS]
    assert len(names) == len(set(names))
    entries = [(point.path, point.entry) for point in SECRET_POINTS]
    assert len(entries) == len(set(entries))
    assert all(point.what.strip() for point in SECRET_POINTS)

    # Every listed entry point really reaches a registration...
    for rel in sorted({point.path for point in SECRET_POINTS}):
        reachers = _registration_reachers(_parse(rel))
        for point in (p for p in SECRET_POINTS if p.path == rel):
            assert point.entry in reachers, f"{point.name} never registers its secret"

    # ...and every registration site in the source is claimed by the inventory
    # above: a new point without a row fails here, and a duplicate row fails the
    # uniqueness checks.
    actual: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        actual.extend(_registration_sites(ast.parse(path.read_text()), rel))
    assert sorted(actual) == sorted(REGISTRATION_SITES)


def test_no_unregistered_path_persists_a_credential_or_issues_a_key() -> None:
    """The only writers/originators are the registered ones."""
    writers: list[str] = []
    generators: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text())
        for name, node in _functions(tree).items():
            for sub in ast.walk(node):
                if _call_name(sub) == "ServerCredentialRecord":
                    writers.append(f"{rel}::{name}")
                if _call_name(sub) == "generate_key":
                    generators.append(f"{rel}::{name}")
                target = sub.targets[0] if isinstance(sub, ast.Assign) else None
                if isinstance(target, ast.Attribute) and target.attr == "env":
                    writers.append(f"{rel}::{name}")

    # Credential env values are persisted in exactly one place...
    assert sorted(set(writers)) == ["discovery/credentials.py::set_env"]
    # ...which registers before it writes.
    set_env = _functions(_parse("discovery/credentials.py"))["set_env"]
    register_line = _min_line(
        set_env, lambda sub: isinstance(sub, ast.Call) and _call_name(sub) == "_register_values"
    )
    first_write = _min_line(
        set_env,
        lambda sub: (
            _call_name(sub) == "ServerCredentialRecord"
            or (
                isinstance(sub, ast.Assign)
                and isinstance(sub.targets[0], ast.Attribute)
                and sub.targets[0].attr == "env"
            )
        ),
    )
    assert register_line < first_write

    # Plaintext agent keys originate in exactly one place, which registers the
    # value before returning it.
    assert sorted(set(generators)) == ["api/routes_policy.py::_issue_agent_key"]
    issuer = _functions(_parse("api/routes_policy.py"))["_issue_agent_key"]
    assert any(_is_secret_register(sub) for sub in ast.walk(issuer))

    # The single persistence funnel: register_server -> set_env.
    callers: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        for name, node in _functions(ast.parse(path.read_text())).items():
            if "set_env" in _calls_in(node):
                callers.add(f"{rel}::{name}")
    assert callers == {"discovery/registry.py::register_server"}

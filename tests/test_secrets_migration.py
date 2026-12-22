"""Acceptance suite for the credentials-at-rest rollout (A4-013).

The criteria-name file: it pins the rollout invariants end to end — codec
round-trip, dual-read from both sides, the CLI migration path, keyless boot
serving a real stdio call, and byte-identical rollback. Unit-level contracts
live in test_secrets_codec.py, test_secrets_cli.py and
test_credentials_encryption.py; this file proves the composed system.

Hermetic by construction: every test generates its own Fernet key (never a
hardcoded one), uses its own server rows, and the autouse fixture clears the
process key slot before and after so nothing leaks into other tests.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

import mcprouter.migrate as migrate
import mcprouter.secrets as secrets_cli
from mcprouter.api.app import create_app
from mcprouter.db import init_db, make_engine
from mcprouter.discovery.credentials import (
    ServerCredentialRecord,
    get_env,
)
from mcprouter.discovery.registry import ServerRegistration, register_server
from mcprouter.execution.invoker import ConnectorToolInvoker
from mcprouter.models import MCPServerRecord
from mcprouter.secrets import (
    SecretsDecryptError,
    SecretsKeyError,
    configure_key,
    is_encrypted,
)
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL, requires_db

SF = sessionmaker[Session]
PLAIN = "acceptance-proof-secret-value-42"
ENV = {"GITHUB_TOKEN": PLAIN}
PROOF_VAR = "MCP_ENV_PROOF_SECRET"

#: A tiny real stdio MCP server whose one tool echoes one environment
#: variable: the child-process side of "the declared env reached the server".
#: Same shape as testbed/stdio_server.py (SDK default env merged with the
#: declared env), minus the repo-root import — only the installed SDK is
#: needed, so no PYTHONPATH has to ride along in the declared env.
_ENV_PROOF_SERVER = """\
import os

from mcp.server.mcpserver import MCPServer

server = MCPServer("env-proof", version="1")


@server.tool(name="echo_env", description="Value of MCP_ENV_PROOF_SECRET")
def echo_env() -> str:
    return os.environ.get("MCP_ENV_PROOF_SECRET", "<unset>")


if __name__ == "__main__":
    server.run("stdio")
"""


@pytest.fixture(autouse=True)
def _clean_key_slot() -> Iterator[None]:
    """The key slot is process state (the CLI and create_app install it):
    never leak it between tests."""
    configure_key(None)
    yield
    configure_key(None)


def _set_key(monkeypatch: pytest.MonkeyPatch, key: bytes) -> str:
    """Point MCPR_SECRETS_KEY at ``key``; returns its text form."""
    value = key.decode("ascii")
    monkeypatch.setenv("MCPR_SECRETS_KEY", value)
    return value


def _server(db: SF, name: str) -> str:
    """A bare stdio server row (credentials hang off it via FK)."""
    with db() as s, s.begin():
        rec = MCPServerRecord(name=name, transport="stdio", stdio_command=["true"])
        s.add(rec)
        s.flush()
        return rec.id


def _plain_row(db: SF, server_id: str, env: dict[str, str] = ENV) -> None:
    """A pre-migration credential row: plaintext, written before any key."""
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=server_id, env=dict(env)))


def _raw(db: SF, server_id: str) -> dict[str, str] | None:
    """The column exactly as stored (ciphertext wrappers or plaintext)."""
    with db() as s:
        rec = s.get(ServerCredentialRecord, server_id)
        return None if rec is None else dict(rec.env)


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


# --- case 1: round-trip under a key; no plaintext in the raw column -----------


@requires_db
def test_round_trip_under_key_keeps_the_exact_env_and_hides_plaintext(
    db: SF,
) -> None:
    """register_server + set_env under a test key -> get_env returns the exact
    original dict, and the raw ServerCredentialRecord.env column (json.dumps
    of rec.env) holds NO plaintext secret substring (A4-013's stated test)."""
    key = Fernet.generate_key()
    configure_key(key.decode("ascii"))

    with db() as s, s.begin():
        rec = register_server(
            s,
            ServerRegistration(
                name="roundtrip-key",
                transport="stdio",
                command=("true",),
                env=ENV,
            ),
        )
        sid = rec.id

    with db() as s:
        assert get_env(s, sid) == ENV  # the exact original dict

    raw = _raw(db, sid)
    assert raw is not None
    assert all(is_encrypted(v) for v in raw.values())
    assert PLAIN not in json.dumps(raw)  # no plaintext anywhere in the column


# --- case 2: keyless boot serves the declared env; encrypt fails loudly -------


@requires_db
async def test_keyless_stdio_call_serves_declared_env_then_fails_loudly_when_encrypted(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """With NO key configured a pre-migration plaintext row still serves a
    real stdio call through the execution path: the child process receives the
    declared env value and the call succeeds. After the CLI encrypts the row
    and the key slot is cleared, the same call fails with the curated
    SecretsKeyError — dual-read pinned from both sides, never ciphertext as
    if it were plaintext."""
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    script = tmp_path / "env_proof_server.py"
    script.write_text(_ENV_PROOF_SERVER)

    # Pre-migration state: the server row, plus a plaintext credential row
    # written directly (a keyless set_env would refuse a non-empty write).
    with db() as s, s.begin():
        rec = register_server(
            s,
            ServerRegistration(
                name="keyless-stdio",
                transport="stdio",
                command=(sys.executable, str(script)),
            ),
        )
        sid = rec.id
        s.flush()
        s.add(ServerCredentialRecord(server_id=sid, env={PROOF_VAR: PLAIN}))
    with db() as s:
        srv = s.get(MCPServerRecord, sid)
        assert srv is not None
        s.expunge(srv)

    # The real execution path: target_for -> get_env -> Connector -> child.
    invoker = ConnectorToolInvoker(db)
    res = await invoker.call_tool(srv, "echo_env", {}, 30.0)
    assert res.is_error is False
    assert res.content[0]["text"] == PLAIN  # the child received the declared env

    # Encrypt the row via the CLI, then clear the key slot.
    _set_key(monkeypatch, Fernet.generate_key())
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    configure_key(None)

    # Now the call fails loudly and by name — not with ciphertext.
    with pytest.raises(SecretsKeyError, match="MCPR_SECRETS_KEY"):
        await invoker.call_tool(srv, "echo_env", {}, 30.0)


# --- case 3: encrypt is idempotent -------------------------------------------


@requires_db
def test_encrypt_is_idempotent_second_run_changes_no_bytes(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two encrypt runs: the first migrates, the second reports already
    encrypted for every row, the row bytes are unchanged, exit 0 both times."""
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "idempotent-encrypt")
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    after_first = _raw(db, sid)
    assert after_first is not None
    assert all(is_encrypted(v) for v in after_first.values())

    assert secrets_cli.main(["encrypt"]) == 0
    out = _out(capsys)
    assert f"{sid}: already encrypted" in out
    assert _raw(db, sid) == after_first  # byte-identical: nothing was rewritten


# --- case 4: wrong key / corrupt ciphertext / version marker ------------------


@requires_db
def test_wrong_key_raises_named_decrypt_error_not_silent_fallback(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Encrypt under key A; read with key B -> SecretsDecryptError naming
    MCPR_SECRETS_KEY. Never a silent fallback to ciphertext."""
    key_a = _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "wrong-key")
    _plain_row(db, sid)
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()

    key_b = Fernet.generate_key().decode("ascii")  # a DIFFERENT key
    assert key_b != key_a
    monkeypatch.setenv("MCPR_SECRETS_KEY", key_b)
    configure_key(key_b)

    with db() as s:
        with pytest.raises(SecretsDecryptError, match="MCPR_SECRETS_KEY"):
            get_env(s, sid)


@requires_db
def test_corrupt_ciphertext_raises_named_decrypt_error(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flip one base64 character of a stored token (the wrapper stays valid
    JSON): decrypting with the right key still fails as a named error."""
    key = _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "corrupt-ciphertext")
    _plain_row(db, sid)
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()

    with db() as s, s.begin():
        rec = s.get(ServerCredentialRecord, sid)
        assert rec is not None
        env = dict(rec.env)
        wrapper = json.loads(env["GITHUB_TOKEN"])
        token = wrapper["ct"]
        wrapper["ct"] = ("A" if token[0] != "A" else "B") + token[1:]
        env["GITHUB_TOKEN"] = json.dumps(wrapper, separators=(",", ":"))
        rec.env = env  # rebind the whole dict: the JSON column is not tracked

    configure_key(key)
    with db() as s:
        with pytest.raises(SecretsDecryptError, match="MCPR_SECRETS_KEY"):
            get_env(s, sid)


@requires_db
def test_version_marker_gates_plaintext_passthrough_and_unknown_version(
    db: SF,
) -> None:
    """A wrapper missing the version marker is NOT the encrypted format:
    is_encrypted False, and dual-read treats it as plaintext. A MARKED value
    with an unknown version is a loud, named SecretsDecryptError."""
    configure_key(Fernet.generate_key().decode("ascii"))

    # Truly unmarked: drop the version marker -> passes through as plaintext.
    lookalike = json.dumps({"ct": "not-a-wrapper"}, separators=(",", ":"))
    assert not is_encrypted(lookalike)
    sid_plain = _server(db, "marker-plaintext")
    _plain_row(db, sid_plain, {"V": lookalike})
    with db() as s:
        assert get_env(s, sid_plain) == {"V": lookalike}

    # Marked with an unknown version -> named failure, never a passthrough.
    unknown = json.dumps({"v": 999, "ct": "whatever"}, separators=(",", ":"))
    assert is_encrypted(unknown)
    sid_marked = _server(db, "marker-unknown-version")
    _plain_row(db, sid_marked, {"V": unknown})
    with db() as s:
        with pytest.raises(SecretsDecryptError, match="unsupported wrapper version"):
            get_env(s, sid_marked)


# --- case 5: rollback restores a byte-identical dict --------------------------


@requires_db
def test_rollback_all_restores_a_byte_identical_dict(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Snapshot get_env pre-encrypt; CLI encrypt; CLI rollback --all; get_env
    equals the snapshot exactly and the raw column is plaintext again."""
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "rollback-all")
    _plain_row(db, sid)
    with db() as s:
        before = get_env(s, sid)  # what the request path sees pre-encrypt
    assert before == ENV

    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    assert secrets_cli.main(["rollback", "--all"]) == 0
    out = _out(capsys)
    assert f"{sid}: restored" in out

    with db() as s:
        assert get_env(s, sid) == before  # same keys, same values, exact
    raw = _raw(db, sid)
    assert raw == ENV  # the column holds plaintext again
    assert not any(is_encrypted(v) for v in (raw or {}).values())


# --- case 6: boot and migration are key-optional ------------------------------


@requires_db
def test_upgrade_and_boot_are_key_optional_with_encrypted_rows(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Encrypted rows + NO key anywhere: init_db and `migrate upgrade` succeed
    without touching mcp_server_credentials (row bytes unchanged), and the
    app boots (healthz ok). The failure is per-call and curated (case 2),
    never a crash-loop; a plaintext-row keyless boot serving a real call is
    case 2's first half."""
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "keyless-boot")
    _plain_row(db, sid)
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()

    # No key anywhere: not in the environment, not in the process slot.
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    configure_key(None)
    before = _raw(db, sid)
    assert before is not None
    assert all(is_encrypted(v) for v in before.values())

    # The one schema-init path and the migration CLI both succeed keyless.
    engine = make_engine(Settings.from_env())
    try:
        init_db(engine)
    finally:
        engine.dispose()
    assert migrate.main(["upgrade"]) == 0
    capsys.readouterr()

    # The credential table was not touched: byte-identical, still encrypted.
    assert _raw(db, sid) == before

    # The app boots keyless with encrypted rows present: healthz is ok.
    with TestClient(create_app(Settings(database_url=TEST_DB_URL), env={})) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


# --- case 7: the status gate --------------------------------------------------


@requires_db
def test_status_gate_exits_one_on_plaintext_and_zero_after_encrypt(
    db: SF,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The acceptance gate (ties into the CLI card's tests in
    test_secrets_cli.py; kept here because the acceptance list names it):
    exit 1 while plaintext rows remain, 0 after encrypt all."""
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db, "status-gate")
    _plain_row(db, sid)

    assert secrets_cli.main(["status"]) == 1
    capsys.readouterr()
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    assert secrets_cli.main(["status"]) == 0

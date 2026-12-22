"""`python -m mcprouter.secrets`: the operator CLI for the at-rest rollout.

status gates on plaintext rows; encrypt writes, reads back, decrypts and
compares before counting a row migrated (and never writes without a key);
rollback is one all-or-nothing transaction and needs an explicit target. No
output line may ever carry a credential value, ciphertext, or the key.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

import mcprouter.secrets as secrets_cli
from mcprouter.discovery.credentials import ServerCredentialRecord, get_env
from mcprouter.models import MCPServerRecord
from mcprouter.secrets import configure_key, encode_env, fingerprint, is_encrypted

from .conftest import requires_db

SF = sessionmaker[Session]
PLAIN = "credential-secret-value-42"
ENV = {"GITHUB_TOKEN": PLAIN}
# Stand-in value for the DSN password in the unreachable-server test: the
# curated FATAL must echo neither it nor the host:port. Never a credential.
REDACTION_CANARY = "example-unreachable-dsn-value"


@pytest.fixture(autouse=True)
def _clean_key_slot() -> Iterator[None]:
    """The key slot is process state (encrypt installs it): never leak it."""
    configure_key(None)
    yield
    configure_key(None)


def _set_key(monkeypatch: pytest.MonkeyPatch, key: bytes) -> str:
    """Point MCPR_SECRETS_KEY at ``key``; returns its text form."""
    value = key.decode("ascii")
    monkeypatch.setenv("MCPR_SECRETS_KEY", value)
    return value


def _server(db: SF, name: str = "gh") -> str:
    with db() as s, s.begin():
        rec = MCPServerRecord(name=name, transport="stdio", stdio_command=["true"])
        s.add(rec)
        s.flush()
        return rec.id


def _plain_row(db: SF, server_id: str, env: dict[str, str] = ENV) -> None:
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=server_id, env=dict(env)))


def _raw(db: SF, server_id: str) -> dict[str, str] | None:
    """The column exactly as stored (ciphertext wrappers or plaintext)."""
    with db() as s:
        rec = s.get(ServerCredentialRecord, server_id)
        return None if rec is None else dict(rec.env)


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


def _last_fatal(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().err.strip().splitlines()[-1]


# --- status -------------------------------------------------------------------


@requires_db
def test_status_no_rows_exits_zero_and_reports_absent_key(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del db
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    assert secrets_cli.main(["status"]) == 0
    out = _out(capsys)
    assert "0 row(s): 0 encrypted, 0 plaintext, 0 empty" in out
    assert "key: absent" in out


@requires_db
def test_status_plaintext_rows_exit_one_with_counts_and_fingerprint_but_no_secrets(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key = _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["status"]) == 1

    out = _out(capsys)
    assert "1 row(s): 0 encrypted, 1 plaintext, 0 empty" in out
    assert f"fingerprint {fingerprint(key)}" in out
    assert key not in out  # the key is never printed, only its fingerprint
    assert PLAIN not in out  # nor any credential value


@requires_db
def test_status_after_encrypt_exits_zero(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    assert secrets_cli.main(["status"]) == 0
    assert "1 row(s): 1 encrypted, 0 plaintext, 0 empty" in _out(capsys)


@requires_db
def test_status_empty_env_row_counts_as_neither(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid, {})

    assert secrets_cli.main(["status"]) == 0  # nothing left to encrypt
    assert "1 row(s): 0 encrypted, 0 plaintext, 1 empty" in _out(capsys)


def test_status_with_malformed_key_is_curated_fatal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MCPR_SECRETS_KEY", "not-a-fernet-key")
    assert secrets_cli.main(["status"]) == 1
    last = _last_fatal(capsys)
    assert last.startswith("FATAL: MCPR_SECRETS_KEY is not valid Fernet key material")
    assert "not-a-fernet-key" not in last


# --- encrypt ------------------------------------------------------------------


@requires_db
def test_empty_env_row_is_skipped_by_encrypt_and_rollback(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The documented rule: no values means nothing to protect or restore."""
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid, {})

    assert secrets_cli.main(["encrypt"]) == 0
    out = _out(capsys)
    assert f"{sid}: skipped empty" in out
    assert "0 migrated, 0 already encrypted, 1 empty, 0 failed" in out
    assert _raw(db, sid) == {}

    assert secrets_cli.main(["rollback", "--all"]) == 0
    out = _out(capsys)
    assert f"{sid}: skipped empty" in out
    assert "0 restored, 0 already plaintext, 1 empty" in out
    assert _raw(db, sid) == {}


@requires_db
def test_encrypt_migrates_row_and_raw_column_holds_no_plaintext(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt"]) == 0

    out = _out(capsys)
    assert f"{sid}: migrated" in out
    assert "1 migrated, 0 already encrypted, 0 empty, 0 failed" in out
    raw = _raw(db, sid)
    assert raw is not None
    assert all(is_encrypted(v) for v in raw.values())
    assert PLAIN not in str(raw)
    assert PLAIN not in out
    with db() as s:
        assert get_env(s, sid) == ENV  # readable through the normal accessor


@requires_db
def test_encrypt_dry_run_verifies_in_memory_and_writes_nothing(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt", "--dry-run"]) == 0

    out = _out(capsys)
    assert f"{sid}: would migrate" in out
    assert "1 would migrate" in out and "nothing written" in out
    assert _raw(db, sid) == ENV  # untouched
    assert secrets_cli.main(["status"]) == 1  # still plaintext


@requires_db
def test_encrypt_rerun_skips_already_encrypted_rows(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    assert secrets_cli.main(["encrypt"]) == 0

    out = _out(capsys)
    assert f"{sid}: already encrypted" in out
    assert "0 migrated, 1 already encrypted, 0 empty, 0 failed" in out


@requires_db
def test_encrypt_server_filter_touches_one_row_only(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    a = _server(db, "a")
    b = _server(db, "b")
    _plain_row(db, a)
    _plain_row(db, b)

    assert secrets_cli.main(["encrypt", "--server", a]) == 0

    out = _out(capsys)
    assert f"{a}: migrated" in out
    assert b not in out
    raw_a, raw_b = _raw(db, a), _raw(db, b)
    assert raw_a is not None and all(is_encrypted(v) for v in raw_a.values())
    assert raw_b == ENV  # other server untouched
    assert secrets_cli.main(["status"]) == 1  # b is still plaintext
    assert "1 encrypted, 1 plaintext" in _out(capsys)


@requires_db
def test_encrypt_unknown_server_is_curated_failure(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    del db

    assert secrets_cli.main(["encrypt", "--server", "no-such-server"]) == 1
    assert _last_fatal(capsys).startswith(
        "FATAL: no stored credentials for server 'no-such-server'"
    )


@requires_db
def test_encrypt_without_key_is_curated_fatal_and_writes_nothing(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    sid = _server(db)
    _plain_row(db, sid)

    assert secrets_cli.main(["encrypt"]) == 1

    assert _last_fatal(capsys).startswith("FATAL: MCPR_SECRETS_KEY is not set")
    assert _raw(db, sid) == ENV


@requires_db
def test_encrypt_completes_a_mixed_row(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dual-read covers a half-migrated row; one encrypt pass completes it."""
    key = _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    wrapped = encode_env({"V": PLAIN}, key)["V"]
    _plain_row(db, sid, {"PLAIN": PLAIN, "WRAPPED": wrapped})

    assert secrets_cli.main(["encrypt"]) == 0
    assert f"{sid}: migrated" in _out(capsys)

    raw = _raw(db, sid)
    assert raw is not None
    assert all(is_encrypted(v) for v in raw.values())
    with db() as s:
        assert get_env(s, sid) == {"PLAIN": PLAIN, "WRAPPED": PLAIN}


# --- rollback -----------------------------------------------------------------


@requires_db
def test_rollback_restores_byte_identical_plaintext(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)
    with db() as s:
        before = get_env(s, sid)  # what the request path sees pre-encrypt

    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    assert secrets_cli.main(["rollback", "--server", sid]) == 0

    out = _out(capsys)
    assert f"{sid}: restored" in out
    assert "rollback: 1 restored, 0 already plaintext, 0 empty" in out
    raw = _raw(db, sid)
    assert raw == before  # the column is the plaintext dict again
    assert not any(is_encrypted(v) for v in (raw or {}).values())
    with db() as s:
        assert get_env(s, sid) == before


@requires_db
def test_rollback_all_and_plaintext_rows_are_noops(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    encrypted = _server(db, "enc")
    plain = _server(db, "plain")
    _plain_row(db, encrypted)
    _plain_row(db, plain)
    assert secrets_cli.main(["encrypt", "--server", encrypted]) == 0
    capsys.readouterr()

    assert secrets_cli.main(["rollback", "--all"]) == 0

    out = _out(capsys)
    assert f"{encrypted}: restored" in out
    assert f"{plain}: already plaintext" in out
    assert "1 restored, 1 already plaintext" in out
    assert _raw(db, encrypted) == ENV
    assert _raw(db, plain) == ENV


@requires_db
def test_rollback_without_key_refuses_and_changes_nothing(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    encrypted_raw = _raw(db, sid)
    assert encrypted_raw is not None and all(is_encrypted(v) for v in encrypted_raw.values())

    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    assert secrets_cli.main(["rollback", "--all"]) == 1

    assert _last_fatal(capsys).startswith("FATAL: MCPR_SECRETS_KEY is not set")
    capsys.readouterr()
    assert _raw(db, sid) == encrypted_raw  # nothing rolled back


@requires_db
def test_rollback_wrong_key_rolls_back_the_whole_invocation(
    db: SF, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_key(monkeypatch, Fernet.generate_key())
    sid = _server(db)
    _plain_row(db, sid)
    assert secrets_cli.main(["encrypt"]) == 0
    capsys.readouterr()
    encrypted_raw = _raw(db, sid)
    configure_key(None)

    _set_key(monkeypatch, Fernet.generate_key())  # a DIFFERENT key
    assert secrets_cli.main(["rollback", "--server", sid]) == 1

    err = capsys.readouterr().err
    assert "FATAL: server " in err and "nothing was rolled back" in err
    assert _raw(db, sid) == encrypted_raw


def test_rollback_requires_exactly_one_explicit_target(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert secrets_cli.main(["rollback"]) == 2
    err = capsys.readouterr().err
    assert "usage: python -m mcprouter.secrets" in err
    assert "exactly one of --server ID or --all" in err

    assert secrets_cli.main(["rollback", "--server", "x", "--all"]) == 2
    assert "exactly one of --server ID or --all" in capsys.readouterr().err


# --- usage and runtime failures ------------------------------------------------


def test_no_subcommand_prints_usage_to_stderr_and_exits_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert secrets_cli.main([]) == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "usage: python -m mcprouter.secrets" in cap.err
    assert "a subcommand is required" in cap.err


def test_unreachable_database_is_fatal_without_the_dsn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    # Built from parts, never as one literal DSN, so the source carries no
    # credential-shaped string; the password stays a canary the FATAL must not echo.
    dsn = make_url("postgresql+psycopg://mcprouter@127.0.0.1:1/x").set(password=REDACTION_CANARY)
    monkeypatch.setenv("MCPR_DATABASE_URL", dsn.render_as_string(hide_password=False))
    assert secrets_cli.main(["status"]) == 1
    err = capsys.readouterr().err
    assert (
        err.strip().splitlines()[-1].startswith("FATAL: database error while reading credentials (")
    )
    assert REDACTION_CANARY not in err and "127.0.0.1:1" not in err

"""`python -m mcprouter.migrate reencrypt`: rotate the credential key ring.

Plaintext rows and rows wrapped under a previous key are re-wrapped under the
current MCPR_SECRETS_KEY through the loader (`get_env`/`set_env`), so reads keep
returning the original dict; a second run reports zero rows and leaves the raw
column byte-identical; an unknown key id and a missing key are curated FATALs
that write nothing and leak no key material.

The migration/session fixtures come from `test_migrations.py` (a scratch
database per test plus a key installed in both the environment and the
process-wide codec).
"""

from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from mcprouter import migrate, secrets_at_rest
from mcprouter.db import init_db
from mcprouter.discovery.credentials import get_env
from mcprouter.secrets_at_rest import Codec, kid_for
from tests.support.migrations import (
    PLAIN_ENV,
    _add_rows,
    _assert_enveloped,
    _plain_rows,
    _raw_env_text,
)

from .conftest import requires_db

pytestmark = requires_db

TOKEN_VALUE = PLAIN_ENV["GITHUB_TOKEN"]


class _Ring:
    """The two settings attributes `Codec.from_settings` reads, with old keys."""

    def __init__(self, key: str, old: tuple[str, ...] = ()) -> None:
        self.secrets_key: str | None = key
        self.secrets_old_keys = old


def test_plaintext_row_is_reencrypted_under_the_current_kid(
    scratch: Engine, fernet_key: str
) -> None:
    init_db(scratch)
    sid = "eeeeeeee-0000-4000-8000-000000000001"
    _plain_rows(scratch, sid)
    assert "env:1:" not in _raw_env_text(scratch, sid)

    assert migrate.reencrypt(scratch) == (1, 0)

    _assert_enveloped(_raw_env_text(scratch, sid), kid_for(fernet_key), *PLAIN_ENV.values())
    with Session(scratch) as s:
        assert get_env(s, sid) == PLAIN_ENV  # the loader still returns the dict


def test_row_under_a_previous_key_moves_to_the_current_kid(
    scratch: Engine, fernet_key: str
) -> None:
    init_db(scratch)
    old_key = Fernet.generate_key().decode()
    old_kid = kid_for(old_key)
    envelope = Codec.from_settings(_Ring(old_key)).encrypt_value(TOKEN_VALUE)
    sid = "eeeeeeee-0000-4000-8000-000000000002"
    _add_rows(scratch, {sid: {"TOKEN": envelope}})
    assert f"env:1:{old_kid}:" in _raw_env_text(scratch, sid)

    # What MCPR_SECRETS_KEY + MCPR_SECRETS_OLD_KEYS installs: the current key
    # encrypts, the previous one decrypts.
    secrets_at_rest.configure(Codec.from_settings(_Ring(fernet_key, (old_key,))))
    assert migrate.reencrypt(scratch) == (1, 0)

    raw = _raw_env_text(scratch, sid)
    assert f"env:1:{kid_for(fernet_key)}:" in raw
    assert f"env:1:{old_kid}:" not in raw
    with Session(scratch) as s:
        assert get_env(s, sid) == {"TOKEN": TOKEN_VALUE}


def test_cli_second_run_reports_zero_rows_and_keeps_the_column(
    scratch: Engine,
    scratch_url: str,
    fernet_key: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_db(scratch)
    sid = "eeeeeeee-0000-4000-8000-000000000003"
    _plain_rows(scratch, sid)
    monkeypatch.setenv("MCPR_DATABASE_URL", scratch_url)

    assert migrate.main(["reencrypt"]) == 0
    assert "reencrypted 1 rows, skipped 0" in capsys.readouterr().out
    raw = _raw_env_text(scratch, sid)
    _assert_enveloped(raw, kid_for(fernet_key), *PLAIN_ENV.values())

    assert migrate.main(["reencrypt"]) == 0
    assert "reencrypted 0 rows" in capsys.readouterr().out
    assert _raw_env_text(scratch, sid) == raw  # idempotent: byte-identical


def test_unknown_kid_is_a_curated_fatal_that_names_only_the_kid(
    scratch: Engine,
    scratch_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    init_db(scratch)  # schema only, before a key is configured
    current = Fernet.generate_key().decode()
    foreign = Fernet.generate_key().decode()
    foreign_kid = kid_for(foreign)
    secret = "placeholder-must-never-leak"
    envelope = Codec.from_settings(_Ring(foreign)).encrypt_value(secret)
    sid = "eeeeeeee-0000-4000-8000-000000000004"
    _add_rows(scratch, {sid: {"TOKEN": envelope}})
    before = _raw_env_text(scratch, sid)

    monkeypatch.setenv("MCPR_DATABASE_URL", scratch_url)
    monkeypatch.setenv("MCPR_SECRETS_KEY", current)
    monkeypatch.delenv("MCPR_SECRETS_OLD_KEYS", raising=False)

    caplog.set_level(logging.DEBUG)
    assert migrate.main(["reencrypt"]) == 1

    err = capsys.readouterr().err
    last = err.strip().splitlines()[-1]
    assert last == (
        f"FATAL: unknown secrets key id {foreign_kid}; "
        "add it to MCPR_SECRETS_OLD_KEYS or run the reencrypt command"
    )
    # Neither stderr nor any log line carries a key or the plaintext value.
    logs = "\n".join(record.getMessage() for record in caplog.records)
    for leaked in (current, foreign, secret):
        assert leaked not in err
        assert leaked not in logs
    assert _raw_env_text(scratch, sid) == before  # nothing was rewritten


def test_cli_without_a_key_is_a_curated_fatal_that_writes_nothing(
    scratch: Engine,
    scratch_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_db(scratch)
    sid = "eeeeeeee-0000-4000-8000-000000000005"
    _plain_rows(scratch, sid)
    before = _raw_env_text(scratch, sid)

    monkeypatch.setenv("MCPR_DATABASE_URL", scratch_url)
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    monkeypatch.delenv("MCPR_SECRETS_OLD_KEYS", raising=False)

    assert migrate.main(["reencrypt"]) == 1
    err = capsys.readouterr().err
    last = err.strip().splitlines()[-1]
    assert last.startswith("FATAL: MCPR_SECRETS_KEY is not set")
    assert _raw_env_text(scratch, sid) == before  # no writes without a key

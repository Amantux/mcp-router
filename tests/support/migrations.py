"""Shared scratch-database and credential-at-rest fixtures (MT-8).

`test_migrations.py` and `test_migrate_reencrypt.py` both need a throwaway
Postgres database and a Fernet key installed both in the process-wide codec
and in the environment. The suite keeps shared test helpers here, not in one
test module imported by another (see test_suite_health).

Each scratch database is named `mcpr_mig_<pid>_<n>` and dropped afterwards, so
schema surgery and credential rewrites never touch the shared test database.
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg import sql
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from mcprouter import secrets_at_rest
from mcprouter.models import MCPServerRecord, ServerCredentialRecord
from mcprouter.secrets_at_rest import Codec
from tests.support.db import TEST_DB_URL

_seq = itertools.count()


def _admin_conninfo() -> str:
    url = make_url(TEST_DB_URL).set(drivername="postgresql", database="postgres")
    return url.render_as_string(hide_password=False)


@pytest.fixture()
def scratch_url() -> Iterator[str]:
    name = f"mcpr_mig_{os.getpid()}_{next(_seq)}"
    with psycopg.connect(_admin_conninfo(), autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_url(TEST_DB_URL).set(database=name).render_as_string(hide_password=False)
    try:
        yield url
    finally:
        with psycopg.connect(_admin_conninfo(), autocommit=True) as c:
            c.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture()
def scratch(scratch_url: str) -> Iterator[Engine]:
    eng = create_engine(scratch_url)
    try:
        yield eng
    finally:
        eng.dispose()


#: Plaintext values used by the migration and reencrypt tests; none may appear
#: in the raw column once a row is encrypted.
PLAIN_ENV = {"GITHUB_TOKEN": "placeholder-alpha-value", "ROUTER_MODE": "placeholder-beta-value"}
SELECT_RAW_ENV = text("SELECT env::text FROM mcp_server_credentials WHERE server_id = :sid")
SELECT_ENV = text("SELECT env FROM mcp_server_credentials WHERE server_id = :sid")


class _KeyedSettings:
    """The two settings attributes `Codec.from_settings` reads."""

    def __init__(self, key: str) -> None:
        self.secrets_key: str | None = key
        self.secrets_old_keys: tuple[str, ...] = ()


@pytest.fixture()
def _codec_reset() -> Iterator[None]:
    """The process-wide codec must never leak into or out of a keyed test."""
    secrets_at_rest.reset()
    yield
    secrets_at_rest.reset()


@pytest.fixture()
def fernet_key(_codec_reset: None, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh key, installed BOTH ways it gets read: the process-wide codec
    (get_env/set_env) and the environment (Settings.from_env, e.g. the CLI)."""
    key = Fernet.generate_key().decode()
    secrets_at_rest.configure(Codec.from_settings(_KeyedSettings(key)))
    monkeypatch.delenv("MCPR_SECRETS_OLD_KEYS", raising=False)
    monkeypatch.setenv("MCPR_SECRETS_KEY", key)
    return key


def _add_rows(scratch: Engine, rows: dict[str, dict[str, str]]) -> None:
    """One server + credential row per entry, env stored exactly as given."""
    with Session(scratch) as s, s.begin():
        for sid, env in rows.items():
            s.add(
                MCPServerRecord(
                    id=sid, name=f"mig-{sid}", transport="stdio", stdio_command=["npx", "x"]
                )
            )
            s.add(ServerCredentialRecord(server_id=sid, env=dict(env)))


def _plain_rows(scratch: Engine, *sids: str) -> None:
    _add_rows(scratch, {sid: dict(PLAIN_ENV) for sid in sids})


def _raw_env_text(scratch: Engine, sid: str) -> str:
    """The column exactly as the database stores it, byte for byte."""
    with scratch.connect() as c:
        return str(c.execute(SELECT_RAW_ENV, {"sid": sid}).scalar_one())


def _raw_env_dict(scratch: Engine, sid: str) -> dict[str, str]:
    with scratch.connect() as c:
        raw = c.execute(SELECT_ENV, {"sid": sid}).scalar_one()
        assert isinstance(raw, dict)
        return raw


def _assert_enveloped(raw: str, kid: str, *plaintexts: str) -> None:
    assert f"env:1:{kid}:" in raw  # the value carries the current key's envelope
    for plain in plaintexts:
        assert plain not in raw  # ...and no plaintext value survives anywhere

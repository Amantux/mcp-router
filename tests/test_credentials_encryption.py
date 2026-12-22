"""Encryption-aware credential access (discovery/credentials): dual-read
get_env, key-aware set_env (keyless refusal ONLY for new/changed writes), the
create_app key wiring, and the curated 409 the API returns when stored
credentials cannot be read or written. The wire format itself is owned by
mcprouter.secrets and covered in test_secrets_codec.py."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api.app import create_app
from mcprouter.discovery.credentials import (
    ServerCredentialRecord,
    env_names,
    get_env,
    set_env,
)
from mcprouter.models import MCPServerRecord
from mcprouter.secrets import (
    SecretsDecryptError,
    SecretsKeyError,
    configure_key,
    current_key,
    is_encrypted,
)
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL, requires_db

SF = sessionmaker[Session]
PLAIN = "credential-secret-value-42"
ENV = {"GITHUB_TOKEN": PLAIN}


@pytest.fixture(autouse=True)
def _clean_key_slot() -> Iterator[None]:
    """The key slot is process state: never leak it between tests."""
    configure_key(None)
    yield
    configure_key(None)


def _key() -> bytes:
    return Fernet.generate_key()


def _server(db: SF, name: str = "gh") -> str:
    """A bare stdio server row (credentials hang off it via FK)."""
    with db() as s, s.begin():
        rec = MCPServerRecord(name=name, transport="stdio", stdio_command=["true"])
        s.add(rec)
        s.flush()
        return rec.id


def _app(secrets_key: str = "") -> FastAPI:
    return create_app(Settings(database_url=TEST_DB_URL, secrets_key=secrets_key), env={})


# --- get_env: dual-read ------------------------------------------------------


@requires_db
def test_get_env_plaintext_row_without_key_reads_unchanged(db: SF) -> None:
    sid = _server(db)
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=sid, env=dict(ENV)))
    with db() as s:
        assert current_key() is None
        assert get_env(s, sid) == ENV  # pre-migration rows keep working keyless


@requires_db
def test_get_env_missing_or_empty_row_is_empty(db: SF) -> None:
    sid = _server(db)
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=sid, env={}))
    with db() as s:
        assert get_env(s, "no-such-id") == {}
        assert get_env(s, sid) == {}


@requires_db
def test_get_env_encrypted_row_without_key_raises_key_error(db: SF) -> None:
    configure_key(_key())
    sid = _server(db)
    with db() as s, s.begin():
        set_env(s, sid, ENV)
    configure_key(None)
    with db() as s:
        with pytest.raises(SecretsKeyError, match="MCPR_SECRETS_KEY"):
            get_env(s, sid)


@requires_db
def test_get_env_wrong_key_raises_decrypt_error(db: SF) -> None:
    configure_key(_key())
    sid = _server(db)
    with db() as s, s.begin():
        set_env(s, sid, ENV)
    configure_key(_key())  # a DIFFERENT key
    with db() as s:
        with pytest.raises(SecretsDecryptError, match="MCPR_SECRETS_KEY"):
            get_env(s, sid)


@requires_db
def test_get_env_mixed_row_dual_reads_per_value(db: SF) -> None:
    """A half-migrated row (wrapped + plaintext values) reads in one pass."""
    configure_key(_key())
    sid = _server(db)
    with db() as s, s.begin():
        set_env(s, sid, ENV)
        rec = s.get(ServerCredentialRecord, sid)
        assert rec is not None
        # rebind the whole dict: an in-place mutation is not tracked on the
        # plain JSON column, so it would never reach the database
        rec.env = {**dict(rec.env), "LEGACY": "old-plaintext-value"}
    with db() as s:
        assert get_env(s, sid) == {**ENV, "LEGACY": "old-plaintext-value"}


# --- set_env: key-aware -------------------------------------------------------


@requires_db
def test_set_env_with_key_stores_no_plaintext_and_round_trips(db: SF) -> None:
    configure_key(_key())
    sid = _server(db)
    with db() as s, s.begin():
        set_env(s, sid, ENV)
    with db() as s:
        rec = s.get(ServerCredentialRecord, sid)
        assert rec is not None
        assert list(rec.env) == list(ENV)  # names pass through
        assert all(is_encrypted(v) for v in rec.env.values())
        assert PLAIN not in str(rec.env)  # raw column holds no plaintext
        assert get_env(s, sid) == ENV


@requires_db
def test_set_env_nonempty_without_key_on_fresh_row_refuses(db: SF) -> None:
    sid = _server(db)
    with db() as s, s.begin():
        with pytest.raises(SecretsKeyError, match="MCPR_SECRETS_KEY"):
            set_env(s, sid, ENV)
    with db() as s:  # refused, nothing stored
        assert s.get(ServerCredentialRecord, sid) is None


@requires_db
def test_set_env_changed_values_without_key_refuse(db: SF) -> None:
    """Changing secret material keyless is refused like a fresh write."""
    sid = _server(db)
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=sid, env=dict(ENV)))
    with db() as s, s.begin():
        with pytest.raises(SecretsKeyError, match="MCPR_SECRETS_KEY"):
            set_env(s, sid, {"GITHUB_TOKEN": "a-different-secret"})


@requires_db
def test_set_env_identical_plaintext_rewrite_without_key_is_noop(db: SF) -> None:
    """Idempotent re-registration/sync of an unchanged row never breaks
    keyless: no raise, values preserved."""
    sid = _server(db)
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=sid, env=dict(ENV)))
    with db() as s, s.begin():
        set_env(s, sid, dict(ENV))
    with db() as s:
        assert get_env(s, sid) == ENV


@requires_db
def test_set_env_empty_without_key_is_noop(db: SF) -> None:
    sid = _server(db)
    with db() as s, s.begin():
        set_env(s, sid, {})  # nothing to protect: no raise
    with db() as s:
        assert get_env(s, sid) == {}


@requires_db
def test_set_env_with_key_migrates_existing_plaintext_row(db: SF) -> None:
    """Forward path: a keyed write re-encrypts a pre-existing plaintext row
    (even when the values are unchanged); dual-read covers the window."""
    sid = _server(db)
    with db() as s, s.begin():
        s.add(ServerCredentialRecord(server_id=sid, env=dict(ENV)))
    configure_key(_key())
    with db() as s, s.begin():
        set_env(s, sid, dict(ENV))
    with db() as s:
        rec = s.get(ServerCredentialRecord, sid)
        assert rec is not None
        assert all(is_encrypted(v) for v in rec.env.values())
        assert get_env(s, sid) == ENV


@requires_db
def test_env_names_works_for_both_formats(db: SF) -> None:
    configure_key(_key())
    a = _server(db, "enc")
    b = _server(db, "plain")
    with db() as s, s.begin():
        set_env(s, a, ENV)
        s.add(ServerCredentialRecord(server_id=b, env=dict(ENV)))
    with db() as s:
        assert env_names(s, [a, b]) == {a: ["GITHUB_TOKEN"], b: ["GITHUB_TOKEN"]}


# --- create_app key wiring ----------------------------------------------------


@requires_db
def test_create_app_with_key_installs_slot_and_never_logs_it(
    db: SF, caplog: pytest.LogCaptureFixture
) -> None:
    del db
    key = _key().decode("ascii")
    caplog.set_level(logging.DEBUG)
    with TestClient(_app(key)):
        assert current_key() == key
        assert key not in caplog.text  # boot never logs the key


@requires_db
def test_create_app_keyless_boot_clears_the_slot(db: SF) -> None:
    """Keyless boot proceeds exactly as before — and a stale slot from an
    earlier keyed app in the same process cannot survive it."""
    configure_key(_key())
    with TestClient(_app()):
        assert current_key() is None


# --- API surfacing: curated 409 ------------------------------------------------


def _create_stdio_with_env(client, name="gh"):
    """POST a stdio server carrying an env secret (helper: TestClient's
    response type is httpx2-flavoured here, so the tests stay untyped)."""
    return client.post(
        "/api/v1/servers",
        json={
            "name": name,
            "transport": "stdio",
            "command": ["true"],
            "env": {"GITHUB_TOKEN": PLAIN},
        },
    )


@requires_db
def test_create_server_with_env_without_key_is_curated_409(db: SF) -> None:
    del db
    with TestClient(_app()) as c:
        r = _create_stdio_with_env(c)
        assert r.status_code == 409
        assert "MCPR_SECRETS_KEY" in r.json()["detail"]
        assert PLAIN not in r.text
        # refused inside the registration transaction: no orphan server row
        assert c.get("/api/v1/servers").json() == []


@requires_db
def test_create_server_with_env_with_key_stores_encrypted(db: SF) -> None:
    key = _key().decode("ascii")
    with TestClient(_app(key)) as c:
        r = _create_stdio_with_env(c)
        assert r.status_code == 201, r.text
        assert r.json()["envNames"] == ["GITHUB_TOKEN"]
        assert PLAIN not in r.text
    with db() as s:
        rows = list(s.scalars(select(ServerCredentialRecord)))
        assert len(rows) == 1
        assert list(rows[0].env) == ["GITHUB_TOKEN"]  # names pass through
        assert all(is_encrypted(v) for v in rows[0].env.values())


@requires_db
def test_refresh_with_wrong_key_is_curated_409(db: SF) -> None:
    with TestClient(_app(_key().decode("ascii"))) as c:
        sid = str(_create_stdio_with_env(c).json()["id"])
    with TestClient(_app(_key().decode("ascii"))) as c:  # a DIFFERENT key
        r = c.post(f"/api/v1/servers/{sid}/refresh")
        assert r.status_code == 409
        assert "MCPR_SECRETS_KEY" in r.json()["detail"]
        assert PLAIN not in r.text

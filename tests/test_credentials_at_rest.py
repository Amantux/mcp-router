"""Credential-at-rest: `discovery.credentials` is the single encrypting path.

The contract pinned here: with a configured codec every `set_env` write stores
`env:1:<kid>:<token>` envelopes (the column stays JSON, names untouched) and
`get_env` round-trips the exact dict; a legacy plaintext row loads unchanged
and is rewritten encrypted on its next write (lazy upgrade); without a key
values stay plaintext (the pre-encryption behaviour); `env_names` reads NAMES
only and works on both.
"""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from mcprouter import secrets_at_rest
from mcprouter.discovery.credentials import env_names, get_env, set_env
from mcprouter.models import MCPServerRecord, ServerCredentialRecord
from mcprouter.secrets_at_rest import Codec, kid_for

from .conftest import requires_db

SF = sessionmaker[Session]

SELECT_ENV = text("SELECT env FROM mcp_server_credentials WHERE server_id = :sid")
SELECT_DATA_TYPE = text(
    "SELECT data_type FROM information_schema.columns"
    " WHERE table_name = 'mcp_server_credentials' AND column_name = 'env'"
)

FERNET_KEY = Fernet.generate_key().decode()
KID = kid_for(FERNET_KEY)
ENVELOPE = f"env:1:{KID}:"
# Distinctive plaintext markers: none may ever appear in the raw column.
ENV = {"GITHUB_TOKEN": "placeholder-alpha-value", "ROUTER_MODE": "placeholder-beta-value"}
LEGACY_ENV = {"TOKEN": ENV["GITHUB_TOKEN"]}


class _Keyed:
    """The two settings attributes `Codec.from_settings` reads."""

    secrets_key: str | None = FERNET_KEY
    secrets_old_keys: tuple[str, ...] = ()


@pytest.fixture(autouse=True)
def _clean_codec():
    """The process-wide codec must never leak into or out of a test."""
    secrets_at_rest.reset()
    yield
    secrets_at_rest.reset()


@pytest.fixture
def keyed() -> Codec:
    """Configure the process-wide codec from a generated Fernet key."""
    codec = Codec.from_settings(_Keyed())
    secrets_at_rest.configure(codec)
    assert codec.current_kid() == KID
    return codec


def _add_server(session: Session, server_id: str, name: str) -> None:
    session.add(
        MCPServerRecord(id=server_id, name=name, transport="stdio", stdio_command=["npx", "x"])
    )


def _raw_env(session: Session, server_id: str) -> dict[str, str]:
    """The column exactly as the database stores it, bypassing our helpers."""
    raw = session.execute(SELECT_ENV, {"sid": server_id}).scalar_one()
    assert isinstance(raw, dict)
    return raw


@requires_db
def test_keyed_set_env_writes_envelopes_and_get_env_roundtrips(db: SF, keyed: Codec) -> None:
    sid = "aaaaaaa1-0000-4000-8000-000000000001"
    with db() as s, s.begin():
        _add_server(s, sid, "at-rest-enc")
        set_env(s, sid, ENV)

    with db() as s:
        assert get_env(s, sid) == ENV  # exact round-trip through the envelope

    with db() as s:
        raw = _raw_env(s, sid)
        assert set(raw) == set(ENV)  # variable names untouched by encryption
        for value in raw.values():
            assert value.startswith(ENVELOPE)
            assert all(plain not in value for plain in ENV.values())
        # The column is still JSON according to the database itself.
        assert s.execute(SELECT_DATA_TYPE).scalar_one() == "json"


@requires_db
def test_legacy_plaintext_row_reads_as_is_and_upgrades_on_write(db: SF, keyed: Codec) -> None:
    sid = "aaaaaaa2-0000-4000-8000-000000000002"
    with db() as s, s.begin():
        _add_server(s, sid, "at-rest-legacy")
        s.add(ServerCredentialRecord(server_id=sid, env=dict(LEGACY_ENV)))

    with db() as s:
        assert get_env(s, sid) == LEGACY_ENV  # plaintext rows load unchanged
        assert _raw_env(s, sid) == LEGACY_ENV  # ...until their next write

    with db() as s, s.begin():
        set_env(s, sid, dict(LEGACY_ENV))  # lazy upgrade: the row is rewritten

    with db() as s:
        raw = _raw_env(s, sid)
        assert set(raw) == {"TOKEN"}
        assert raw["TOKEN"].startswith(ENVELOPE)
        assert all(plain not in value for value in raw.values() for plain in LEGACY_ENV.values())
        assert get_env(s, sid) == LEGACY_ENV


@requires_db
def test_without_a_key_values_stay_plaintext(db: SF) -> None:
    assert secrets_at_rest.configured().at_rest == "plaintext"  # nothing configured
    sid = "aaaaaaa3-0000-4000-8000-000000000003"
    with db() as s, s.begin():
        _add_server(s, sid, "at-rest-plain")
        set_env(s, sid, ENV)

    with db() as s:
        assert get_env(s, sid) == ENV
        assert _raw_env(s, sid) == ENV  # raw SELECT still shows the plaintext

    # An explicitly configured plaintext codec behaves identically.
    secrets_at_rest.configure(Codec.plaintext())
    sid2 = "aaaaaaa4-0000-4000-8000-000000000004"
    with db() as s, s.begin():
        _add_server(s, sid2, "at-rest-plain-explicit")
        set_env(s, sid2, ENV)
    with db() as s:
        assert get_env(s, sid2) == ENV
        assert _raw_env(s, sid2) == ENV


@requires_db
def test_env_names_reads_names_on_plaintext_and_encrypted_rows(db: SF, keyed: Codec) -> None:
    plain_id = "aaaaaaa5-0000-4000-8000-000000000005"
    enc_id = "aaaaaaa6-0000-4000-8000-000000000006"
    with db() as s, s.begin():
        _add_server(s, plain_id, "at-rest-names-plain")
        _add_server(s, enc_id, "at-rest-names-enc")
        s.add(ServerCredentialRecord(server_id=plain_id, env={"ZETA": "x", "ALPHA": "y"}))
        set_env(s, enc_id, ENV)

    with db() as s:
        assert env_names(s, [plain_id, enc_id]) == {
            plain_id: ["ALPHA", "ZETA"],
            enc_id: sorted(ENV),
        }
        assert env_names(s, []) == {}


@requires_db
def test_server_without_credentials_reads_as_empty_dict(db: SF, keyed: Codec) -> None:
    sid = "aaaaaaa7-0000-4000-8000-000000000007"
    with db() as s, s.begin():
        _add_server(s, sid, "at-rest-empty")
    with db() as s:
        assert get_env(s, sid) == {}
        assert env_names(s, [sid]) == {}

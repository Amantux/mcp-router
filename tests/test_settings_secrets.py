"""P-106: secret settings never leak (repr, logs, error text), every secret
has a `_FILE` variant that wins, and env-provided keys meet a minimum length."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from mcprouter.settings import SETTINGS_SPEC, AoaiSettings, Settings

LONG = "x" * 32


def _new_key() -> str:
    """A fresh, valid Fernet key: the same oracle the settings use."""
    return Fernet.generate_key().decode()


SECRETS_KEY = _new_key()
SECRETS_OLD_1 = _new_key()
SECRETS_OLD_2 = _new_key()
CANARIES = {
    "MCPR_DATABASE_URL": "postgresql+psycopg://u:canary-dsn-pw-0001@db/x",
    "MCPR_AGENT_KEYS": "bot:canary-agent-key-000000000000000002",
    "MCPR_ADMIN_TOKEN": "canary-admin-token-00000000000000000003",
    "MCPR_DECISION_API_KEY": "canary-decision-key-0004",
    "MCPR_AOAI_API_KEY": "canary-aoai-key-0005",
    "MCPR_SECRETS_KEY": SECRETS_KEY,
    "MCPR_SECRETS_OLD_KEYS": f"{SECRETS_OLD_1},{SECRETS_OLD_2}",
}
# The distinctive part of each canary (what must never appear anywhere).
NEEDLES = (
    "canary-dsn-pw-0001",
    "canary-agent-key",
    "canary-admin-token",
    "canary-decision",
    "canary-aoai",
    SECRETS_KEY,
    SECRETS_OLD_1,
    SECRETS_OLD_2,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.startswith("MCPR_"):
            monkeypatch.delenv(k)


def _set_all(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in CANARIES.items():
        monkeypatch.setenv(k, v)


def test_secret_vars_are_exactly_the_canaries() -> None:
    assert {s.env for s in SETTINGS_SPEC if s.secret} == set(CANARIES)
    assert all(s.file_var == f"{s.env}_FILE" for s in SETTINGS_SPEC if s.secret)


def test_canaries_absent_from_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all(monkeypatch)
    s = Settings.from_env()
    assert s.admin_token == CANARIES["MCPR_ADMIN_TOKEN"]  # parsed, just hidden
    for text in (repr(s), str(s), repr(s.aoai()), repr(AoaiSettings.from_env())):
        for needle in NEEDLES:
            assert needle not in text, needle


def test_canaries_absent_from_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mcprouter.logging import configure_logging

    _set_all(monkeypatch)
    s = Settings.from_env()
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        configure_logging(s)
        with caplog.at_level(logging.DEBUG):
            logging.getLogger("mcprouter.probe").info("settings=%r", s)
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
    for needle in NEEDLES:
        assert needle not in caplog.text


@pytest.mark.parametrize("var", sorted(CANARIES))
def test_file_variant_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str) -> None:
    if var == "MCPR_SECRETS_KEY":
        other = _new_key()
        expected: object = other
    elif var == "MCPR_SECRETS_OLD_KEYS":
        other = f"{_new_key()}, {_new_key()}"
        expected = tuple(part.strip() for part in other.split(","))
    else:
        other = CANARIES[var].replace("canary", "fromfile")
        expected = other
    f = tmp_path / "secret"
    f.write_text(f"  {other}\n")
    monkeypatch.setenv(var, CANARIES[var])
    monkeypatch.setenv(f"{var}_FILE", str(f))
    spec = next(s for s in SETTINGS_SPEC if s.env == var)
    assert getattr(Settings.from_env(), spec.name) == expected


@pytest.mark.parametrize("var", sorted(CANARIES))
@pytest.mark.parametrize("problem", ["missing", "oversized", "not-utf8", "empty"])
def test_bad_file_names_var_not_content_or_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str, problem: str
) -> None:
    f = tmp_path / "canary-path-secret"
    if problem == "oversized":
        f.write_text("canary-content" * 6000)
    elif problem == "not-utf8":
        f.write_bytes(b"canary-content\xff\xfe")
    elif problem == "empty":
        f.write_text(" \n")
    monkeypatch.setenv(f"{var}_FILE", str(f))
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    msg = str(ei.value)
    assert msg.startswith(f"{var}_FILE:")
    assert "canary" not in msg and str(tmp_path) not in msg


def test_aoai_unreadable_key_file_is_curated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCPR_AOAI_API_KEY_FILE", "/nonexistent/canary-aoai-path")
    with pytest.raises(ValueError) as ei:
        AoaiSettings.from_env()
    assert "canary" not in str(ei.value) and "MCPR_AOAI_API_KEY_FILE" in str(ei.value)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("MCPR_ADMIN_TOKEN", "short-canary-token"),
        ("MCPR_AGENT_KEYS", "bot:short-canary"),
        ("MCPR_AGENT_KEYS", f"a:{LONG}, b:short-canary"),
    ],
)
def test_short_keys_rejected_without_echo(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    assert str(ei.value).startswith(f"{var}:") and "canary" not in str(ei.value)


def test_long_keys_accepted_and_list_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCPR_ADMIN_TOKEN", LONG)
    monkeypatch.setenv("MCPR_AGENT_KEYS", f" a:{LONG} , b:{LONG}y ,")
    s = Settings.from_env()
    assert s.admin_token == LONG and s.agent_keys == f"a:{LONG},b:{LONG}y"


def test_kwargs_path_unchanged() -> None:
    # Tests and embedders build Settings directly: no length policy there.
    assert Settings(admin_token="x", agent_keys="a:k").admin_token == "x"


def test_secret_with_control_chars_rejected_without_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCPR_AGENT_KEYS", f"a:canary{LONG}\x07")
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    assert "canary" not in str(ei.value)


def test_admin_token_file_reaches_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.conftest import TEST_DB_URL, _db_available

    if not _db_available():
        pytest.skip("compose db not running")

    from fastapi.testclient import TestClient

    from mcprouter.api.app import create_app

    f = tmp_path / "admin"
    f.write_text(CANARIES["MCPR_ADMIN_TOKEN"] + "\n")
    monkeypatch.setenv("MCPR_ADMIN_TOKEN_FILE", str(f))
    monkeypatch.setenv("MCPR_DATABASE_URL", TEST_DB_URL)
    with TestClient(create_app(Settings.from_env(), env={})) as c:
        ok = c.get(
            "/api/v1/servers",
            headers={"Authorization": f"Bearer {CANARIES['MCPR_ADMIN_TOKEN']}"},
        )
        assert ok.status_code == 200
        assert c.get("/api/v1/servers", headers={"Authorization": "Bearer wrong"}).status_code in (
            401,
            403,
        )


# --- credential-at-rest keys: Fernet validation ------------------------------

KEY_MSG = "MCPR_SECRETS_KEY is not a valid Fernet key (expected urlsafe-base64 of 32 bytes)"
OLD_KEYS_MSG = (
    "MCPR_SECRETS_OLD_KEYS is not a valid Fernet key (expected urlsafe-base64 of 32 bytes)"
)


def test_valid_secrets_key_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _new_key()
    monkeypatch.setenv("MCPR_SECRETS_KEY", f"  {key}  ")
    assert Settings.from_env().secrets_key == key


def test_malformed_secrets_key_is_curated(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = "definitely not a fernet key"
    monkeypatch.setenv("MCPR_SECRETS_KEY", bad)
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    msg = str(ei.value)
    assert msg == KEY_MSG
    assert bad not in msg
    assert "Traceback" not in msg
    assert "cryptography" not in msg
    assert "AES" not in msg
    assert ei.value.__cause__ is None and ei.value.__suppress_context__ is True


def test_secrets_key_file_wins_over_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    file_key = _new_key()
    path = tmp_path / "secrets_key"
    path.write_text(f"{file_key}\n")
    monkeypatch.setenv("MCPR_SECRETS_KEY", _new_key())
    monkeypatch.setenv("MCPR_SECRETS_KEY_FILE", str(path))
    assert Settings.from_env().secrets_key == file_key


def test_unreadable_secrets_key_file_is_curated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "missing-key"
    monkeypatch.setenv("MCPR_SECRETS_KEY", _new_key())
    monkeypatch.setenv("MCPR_SECRETS_KEY_FILE", str(missing))
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    msg = str(ei.value)
    assert msg == "MCPR_SECRETS_KEY_FILE: cannot read the key file"
    assert str(missing) not in msg


def test_old_keys_parse_to_tuple(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = (_new_key(), _new_key())
    monkeypatch.setenv("MCPR_SECRETS_OLD_KEYS", f"{keys[0]}, {keys[1]}")
    assert Settings.from_env().secrets_old_keys == keys


def test_one_bad_old_key_names_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = "still-not-a-fernet-key"
    monkeypatch.setenv("MCPR_SECRETS_OLD_KEYS", f"{_new_key()},{bad}")
    with pytest.raises(ValueError) as ei:
        Settings.from_env()
    msg = str(ei.value)
    assert msg == OLD_KEYS_MSG
    assert bad not in msg
    assert "Traceback" not in msg


def test_secrets_unset_means_none_and_empty_tuple() -> None:
    settings = Settings.from_env({})
    assert settings.secrets_key is None
    assert settings.secrets_old_keys == ()
    assert Settings().secrets_key is None
    assert Settings().secrets_old_keys == ()

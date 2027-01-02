"""Every runtime plaintext secret is registered for log redaction.

Canary tests for the three entry points: credential storage/read (self-heal),
agent-key issuance, and untrusted config import. Plaintext only — a hash is
never registered, and no ciphertext exists on these paths.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

import mcprouter.logging as applog
from mcprouter.api import deps_auth
from mcprouter.api.deps_auth import configure_security, hash_key
from mcprouter.api.routes_policy import router
from mcprouter.discovery.config_import import import_config, parse_mcp_servers_config
from mcprouter.discovery.credentials import ServerCredentialRecord, get_env, set_env
from mcprouter.logging import SecretRegistry
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL

ADMIN = "admin_" + "s" * 40
H_ADMIN = {"Authorization": f"Bearer {ADMIN}"}
ENV_SECRET = "example-env-token-placeholder"
IMPORT_SECRET = "example-import-token-placeholder"


def _fresh_registry(monkeypatch: pytest.MonkeyPatch) -> SecretRegistry:
    """Install a fresh registry as the module singleton (all readers late-bind)."""
    fresh = SecretRegistry()
    monkeypatch.setattr(applog, "secret_registry", fresh)
    return fresh


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> SecretRegistry:
    return _fresh_registry(monkeypatch)


def _server_id(session: Session, name: str = "imported") -> str:
    report = import_config(session, {"mcpServers": {name: {"command": "npx", "args": []}}})
    session.commit()
    assert len(report.created) == 1
    return report.created[0].id


# ------------------------------------------------------------------ credentials
@pytest.mark.db
def test_set_env_registers_every_plaintext_value(
    registry: SecretRegistry, sec_db: sessionmaker[Session]
) -> None:
    with sec_db() as s:
        server_id = _server_id(s)
        set_env(s, server_id, {"TOKEN": ENV_SECRET})
        s.commit()
    assert registry.snapshot() == (ENV_SECRET,)


@pytest.mark.db
def test_get_env_self_heals_a_fresh_registry(
    monkeypatch: pytest.MonkeyPatch, sec_db: sessionmaker[Session]
) -> None:
    # Persist the way an earlier process would have, then simulate a restart.
    with sec_db() as s:
        server_id = _server_id(s)
        s.add(ServerCredentialRecord(server_id=server_id, env={"TOKEN": ENV_SECRET}))
        s.commit()
    registry = _fresh_registry(monkeypatch)
    assert registry.snapshot() == ()
    with sec_db() as s:
        assert get_env(s, server_id) == {"TOKEN": ENV_SECRET}
    assert registry.snapshot() == (ENV_SECRET,)


# ------------------------------------------------------------- agent-key issuance
@pytest.fixture()
def policy_client(sec_db: sessionmaker[Session]) -> Iterator[TestClient]:
    deps_auth._reset_dev_warning_for_tests()
    app = FastAPI()
    app.state.settings = Settings(database_url=TEST_DB_URL)
    app.state.engine = sec_db.kw["bind"]
    app.state.session_factory = sec_db
    configure_security(app, {"MCPR_ADMIN_TOKEN": ADMIN})
    app.include_router(router)
    yield TestClient(app)


@pytest.mark.db
def test_rotate_key_registers_the_plaintext_not_the_hash(
    registry: SecretRegistry, policy_client: TestClient
) -> None:
    created = policy_client.post("/api/v1/principals", json={"agentId": "canary"}, headers=H_ADMIN)
    assert created.status_code == 201
    principal_id = created.json()["id"]

    rotated = policy_client.post(f"/api/v1/principals/{principal_id}/rotate-key", headers=H_ADMIN)
    assert rotated.status_code == 200
    api_key = rotated.json()["apiKey"]
    snap = registry.snapshot()
    assert api_key in snap
    assert hash_key(api_key) not in snap


@pytest.mark.db
def test_create_principal_registers_the_plaintext_not_the_hash(
    registry: SecretRegistry, policy_client: TestClient
) -> None:
    created = policy_client.post("/api/v1/principals", json={"agentId": "canary"}, headers=H_ADMIN)
    assert created.status_code == 201
    api_key = created.json()["apiKey"]
    snap = registry.snapshot()
    assert api_key in snap
    assert hash_key(api_key) not in snap


# --------------------------------------------------------------- config import
def test_parse_config_registers_env_values(registry: SecretRegistry) -> None:
    parse_mcp_servers_config(
        {"mcpServers": {"github": {"command": "npx", "env": {"GITHUB_TOKEN": IMPORT_SECRET}}}}
    )
    assert registry.snapshot() == (IMPORT_SECRET,)


@pytest.mark.db
def test_import_config_registers_env_values(
    registry: SecretRegistry, sec_db: sessionmaker[Session]
) -> None:
    with sec_db() as s:
        report = import_config(
            s,
            {
                "mcpServers": {
                    "github": {
                        "command": "npx",
                        "args": ["-y", "gh-mcp"],
                        "env": {"GITHUB_TOKEN": IMPORT_SECRET},
                    }
                }
            },
        )
        s.commit()
        assert [r.name for r in report.created] == ["github"]
        stored = get_env(s, report.created[0].id)
    assert stored == {"GITHUB_TOKEN": IMPORT_SECRET}
    assert IMPORT_SECRET in registry.snapshot()
    # Only the plaintext credential itself is registered.
    assert all(value == IMPORT_SECRET for value in registry.snapshot())

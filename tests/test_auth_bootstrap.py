"""Idea 341: a key rotated through the API outlives a restart.

`MCPR_AGENT_KEYS` used to rewrite the stored hash on every boot, silently
reviving a key the admin had rotated away. The row's `rotated_at` is now the
authority marker: bootstrap never touches such a row's key_hash and reports the
drift once (`auth.bootstrap.stale_env`, agent id only). Never-rotated rows keep
the documented env-wins behaviour.
"""

from __future__ import annotations

import logging
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api.app import create_app
from mcprouter.api.deps_auth import SecurityConfig, bootstrap_principals, hash_key
from mcprouter.models import AgentPrincipal, utcnow
from mcprouter.settings import Settings

from .conftest import TEST_DB_URL, requires_db

pytestmark = requires_db

ADMIN = "adm_" + "z" * 40
OLD_KEY = "old_" + "o" * 40
H_ADMIN = {"Authorization": f"Bearer {ADMIN}"}
H_OLD = {"Authorization": f"Bearer {OLD_KEY}"}


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _boot(*, agent_keys: str = f"alice:{OLD_KEY}") -> TestClient:
    """One process start on this worker's database (no lifespan: auth only)."""
    settings = Settings(database_url=TEST_DB_URL, agent_keys=agent_keys)
    return TestClient(create_app(settings, env={"MCPR_ADMIN_TOKEN": ADMIN}))


def _factory(c: TestClient) -> sessionmaker[Session]:
    return cast(sessionmaker[Session], cast(Any, c.app).state.session_factory)


def _principal(s: Session, agent_id: str = "alice") -> AgentPrincipal:
    return s.scalars(select(AgentPrincipal).where(AgentPrincipal.agent_id == agent_id)).one()


# --------------------------------------------------- restart after rotation
def test_rotated_key_survives_a_restart_with_a_stale_env(
    db: sessionmaker[Session],  # the fixture also wipes every app table after the test
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The point of the card: rotate via the API, restart with the SAME (now
    retired) MCPR_AGENT_KEYS, and the retired key must stay dead while the new
    key keeps working."""
    first = _boot()
    with _factory(first)() as s:
        pid = _principal(s).id
    rotated = first.post(f"/api/v1/principals/{pid}/rotate-key", headers=H_ADMIN)
    assert rotated.status_code == 200
    new_key = rotated.json()["apiKey"]
    assert new_key != OLD_KEY

    caplog.set_level(logging.WARNING, logger="mcprouter.auth.principals")
    second = _boot()  # restart: same env (still the retired key), same database

    assert second.get("/api/v1/me", headers=H_OLD).status_code == 401
    me = second.get("/api/v1/me", headers=_bearer(new_key))
    assert me.status_code == 200 and me.json()["agentId"] == "alice"

    warnings = [r for r in caplog.records if r.getMessage().startswith("auth.bootstrap.stale_env")]
    assert len(warnings) == 1  # exactly one per stale agent, per start
    line = warnings[0].getMessage()
    assert "agent=alice" in line
    # The row's stored digest is the one /me matched above, so asserting on it
    # covers "neither the key nor the digest stored for it is logged" without
    # the test hashing the returned key itself.
    with _factory(second)() as s:
        stored_hash = _principal(s).key_hash
    for secret in (OLD_KEY, new_key, stored_hash, hash_key(OLD_KEY)):
        assert secret not in line
    assert OLD_KEY not in caplog.text and hash_key(OLD_KEY) not in caplog.text


def test_a_never_rotated_env_row_is_still_overwritten_on_restart(
    db: sessionmaker[Session],  # the fixture also wipes every app table after the test
) -> None:
    """Pin the documented env-wins behaviour for rows the API never rotated."""
    assert _boot().get("/api/v1/me", headers=H_OLD).status_code == 200  # created from the env

    newer = "env_" + "e" * 40
    second = _boot(agent_keys=f"alice:{newer}")
    assert second.get("/api/v1/me", headers=H_OLD).status_code == 401
    assert second.get("/api/v1/me", headers=_bearer(newer)).status_code == 200


# --------------------------------------------------------------- ownership
def _bootstrap(s: Session) -> None:
    settings = Settings(database_url=TEST_DB_URL, agent_keys=f"alice:{OLD_KEY}")
    bootstrap_principals(s, settings, SecurityConfig.build(settings, {}))
    s.commit()


def test_managed_by_follows_the_writer(db: sessionmaker[Session]) -> None:
    with db() as s:
        s.add(
            AgentPrincipal(
                agent_id="carol", key_hash=hash_key("carol_" + "c" * 40), managed_by="api"
            )
        )
        s.commit()
        _bootstrap(s)
        alice = _principal(s)
        assert (alice.managed_by, alice.rotated_at) == ("env", None)
        carol = _principal(s, "carol")
        # No env entry for carol: the API row keeps its owner and is no rotation.
        assert (carol.managed_by, carol.rotated_at) == ("api", None)


def test_a_rotated_row_is_never_rewritten_and_keeps_its_owner(
    db: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    rotated_hash = hash_key("rotated_" + "r" * 40)
    with db() as s:
        s.add(
            AgentPrincipal(
                agent_id="alice",
                key_hash=rotated_hash,
                managed_by="api",
                rotated_at=utcnow(),
            )
        )
        s.commit()
        with caplog.at_level(logging.WARNING, logger="mcprouter.auth.principals"):
            _bootstrap(s)
        row = _principal(s)
        assert row.key_hash == rotated_hash
        assert (row.managed_by, row.rotated_at is not None) == ("api", True)
    stale = [r for r in caplog.records if r.getMessage().startswith("auth.bootstrap.stale_env")]
    assert [r.getMessage() for r in stale] == ["auth.bootstrap.stale_env agent=alice"]


def test_env_taking_over_a_never_rotated_api_row_claims_ownership(
    db: sessionmaker[Session],
) -> None:
    """The env writing the key means the env owns the row: managed_by flips."""
    with db() as s:
        s.add(
            AgentPrincipal(agent_id="alice", key_hash=hash_key("api_" + "p" * 40), managed_by="api")
        )
        s.commit()
        _bootstrap(s)
        row = _principal(s)
        assert row.key_hash == hash_key(OLD_KEY)
        assert (row.managed_by, row.rotated_at) == ("env", None)

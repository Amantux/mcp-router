"""A4-006: a rejected credential is audited per client IP and throttled on both
the REST API and the /mcp gateway; a valid credential never is.

The audit line may only say: socket peer IP, a 12-hex sha256 prefix of the
presented credential (or ``-``), and the transport. Never the credential and
never whether a principal/key exists (docs/security-model.md section 1).
"""

from __future__ import annotations

import logging
import re

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mcprouter.api import deps_auth
from mcprouter.api.deps_auth import (
    SecurityConfig,
    bootstrap_principals,
    get_principal,
    hash_key,
    require_admin,
)
from mcprouter.auth.failed_auth import TOO_MANY_AUTH_FAILURES, note_failed_auth
from mcprouter.limits import (
    AUTH_FAIL_LIMIT_PER_MIN,
    AUTH_FAIL_RETRY_AFTER_S,
    LimiterRegistry,
    make_limiters,
)
from mcprouter.models import AgentPrincipal
from mcprouter.settings import Settings
from tests.support.gateway import world as world  # noqa: F401 — fixture

from .conftest import TEST_DB_URL

KEY = "fa_" + "k" * 40
ADMIN = "adm_" + "f" * 40
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
_FP = re.compile(r"fingerprint='([0-9a-f]{12})'")


def _app(
    factory: sessionmaker[Session], *, agent_keys: str = "", admin_token: str | None = None
) -> FastAPI:
    settings = Settings(database_url=TEST_DB_URL, agent_keys=agent_keys)
    app = FastAPI()
    app.state.settings = settings
    app.state.engine = factory.kw["bind"]
    app.state.session_factory = factory
    app.state.limiters = make_limiters(settings)
    app.state.security = SecurityConfig.build(settings, {"MCPR_ADMIN_TOKEN": admin_token or ""})
    with factory() as s:
        bootstrap_principals(s, settings, app.state.security)
        s.commit()

    @app.get("/whoami")
    def whoami(p: AgentPrincipal = Depends(get_principal)) -> dict[str, str]:
        return {"agent": p.agent_id}

    @app.get("/admin")
    def admin(_: None = Depends(require_admin)) -> dict[str, str]:
        return {"ok": "yes"}

    return app


@pytest.fixture()
def rest(db: sessionmaker[Session]) -> TestClient:
    deps_auth._reset_dev_warning_for_tests()
    return TestClient(_app(db, agent_keys=f"alice:{KEY}", admin_token=ADMIN))


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "mcprouter.audit"]


# --------------------------------------------------------------- the budget
def test_the_nth_failure_is_401_and_the_next_is_429(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pure unit: the helper's budget arithmetic and audit fields, no DB."""
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    clock = iter([1000.0 + i for i in range(10)])

    class Clock:
        def __call__(self) -> float:
            return next(clock)

    lim = LimiterRegistry({"auth": 2}, clock=Clock()).surface("auth")
    # Per client IP, independent of the credential: the 2nd failure for an IP
    # is still 401, the 3rd (N+1) is 429.
    assert note_failed_auth(lim, "10.0.0.1", "Bearer one", via="rest") is False
    assert note_failed_auth(lim, "10.0.0.2", "Bearer one", via="rest") is False
    assert note_failed_auth(lim, "10.0.0.1", "Bearer two", via="rest") is False
    assert note_failed_auth(lim, "10.0.0.1", "Bearer three", via="rest") is True
    assert note_failed_auth(lim, "10.0.0.2", None, via="rest") is False
    assert note_failed_auth(lim, "10.0.0.2", None, via="rest") is True

    lines = _audit_lines(caplog)
    assert len(lines) == 6  # every failure is audited, including the throttled ones
    assert f"fingerprint='{hash_key('one')[:12]}'" in lines[0]
    assert "fingerprint='-'" in lines[4]  # no readable token: no fingerprint
    assert "client='10.0.0.1'" in lines[0] and "via='rest'" in lines[0]


def test_rest_storm_is_audited_then_throttled(
    rest: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    bodies: list[str] = []
    for i in range(AUTH_FAIL_LIMIT_PER_MIN):
        r = rest.get("/whoami", headers={"Authorization": f"Bearer wrong-{i}"})
        assert r.status_code == 401, i
        bodies.append(r.text)
    # The Nth failure in the window still answers 401 (above); the next one 429.
    r = rest.get("/whoami", headers={"Authorization": "Bearer wrong-last"})
    bodies.append(r.text)
    assert r.status_code == 429
    assert r.headers["retry-after"] == str(AUTH_FAIL_RETRY_AFTER_S)
    assert r.json() == {"detail": TOO_MANY_AUTH_FAILURES}
    assert "www-authenticate" not in r.headers

    lines = _audit_lines(caplog)
    assert len(lines) == AUTH_FAIL_LIMIT_PER_MIN + 1
    assert all(line.startswith("auth.failed ") and "client='testclient'" in line for line in lines)
    assert all("via='rest'" in line for line in lines)
    prints = [_FP.search(line) for line in lines]
    assert all(m is not None for m in prints)
    assert len({m.group(1) for m in prints if m}) == len(lines)  # distinct guesses
    # Neither the configured key nor any presented credential reaches a log or
    # a response body; only the 12-hex fingerprint does.
    assert KEY not in caplog.text
    assert "wrong-" not in caplog.text
    assert all(KEY not in b and "wrong-" not in b for b in bodies)
    assert hash_key("wrong-0")[:12] in lines[0]


def test_a_valid_key_is_never_throttled_or_audited(
    rest: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    for i in range(AUTH_FAIL_LIMIT_PER_MIN + 1):  # exhaust the IP's budget
        rest.get("/whoami", headers={"Authorization": f"Bearer wrong-{i}"})
    before = len(_audit_lines(caplog))
    r = rest.get("/whoami", headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 200 and r.json() == {"agent": "alice"}
    assert len(_audit_lines(caplog)) == before  # a success is not an auth.failed line
    assert KEY not in caplog.text


@pytest.mark.parametrize("header", [None, "Bearer ", "Basic x", f"Bearer  {KEY}"])
def test_a_failure_without_a_readable_token_has_no_fingerprint(
    rest: TestClient, caplog: pytest.LogCaptureFixture, header: str | None
) -> None:
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    headers = {} if header is None else {"Authorization": header}
    assert rest.get("/whoami", headers=headers).status_code == 401
    (line,) = _audit_lines(caplog)
    assert "fingerprint='-'" in line and "via='rest'" in line


def test_wrong_admin_token_counts_toward_the_budget(
    db: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    deps_auth._reset_dev_warning_for_tests()
    c = TestClient(_app(db, agent_keys=f"alice:{KEY}", admin_token=ADMIN))
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    for _ in range(AUTH_FAIL_LIMIT_PER_MIN):
        assert c.get("/admin", headers={"Authorization": f"Bearer {ADMIN}x"}).status_code == 401
    assert c.get("/admin", headers={"Authorization": f"Bearer {ADMIN}x"}).status_code == 429
    assert len(_audit_lines(caplog)) == AUTH_FAIL_LIMIT_PER_MIN + 1


def test_unconfigured_admin_403_is_not_a_failed_auth(
    db: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """No admin token outside dev mode is config state, not a guess."""
    deps_auth._reset_dev_warning_for_tests()
    c = TestClient(_app(db, agent_keys=f"alice:{KEY}"))
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    for _ in range(AUTH_FAIL_LIMIT_PER_MIN + 2):
        assert c.get("/admin").status_code == 403
    assert _audit_lines(caplog) == []


def test_dev_mode_never_audits_or_throttles(
    db: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    deps_auth._reset_dev_warning_for_tests()
    c = TestClient(_app(db))
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    for _ in range(AUTH_FAIL_LIMIT_PER_MIN + 5):
        r = c.get("/whoami")
        assert r.status_code == 200 and r.json() == {"agent": deps_auth.DEV_AGENT_ID}
    assert _audit_lines(caplog) == []
    with db() as s:  # the synthetic dev principal is never persisted or stamped
        assert s.scalars(select(AgentPrincipal)).all() == []


# ----------------------------------------------------------------- gateway
def test_gateway_storm_is_audited_then_throttled(
    world: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    # base_url sets Host: 127.0.0.1:8000, which the gateway's DNS-rebinding
    # allowlist accepts (TestClient's default Host carries no port).
    with TestClient(world["app"], base_url="http://127.0.0.1:8000") as c:  # type: ignore[arg-type]
        for i in range(AUTH_FAIL_LIMIT_PER_MIN):
            r = c.post("/mcp", json=PING, headers={"Authorization": f"Bearer wrong-{i}"})
            assert r.status_code == 401, i
        r = c.post("/mcp", json=PING, headers={"Authorization": "Bearer wrong-last"})
    assert r.status_code == 429
    assert r.headers["retry-after"] == str(AUTH_FAIL_RETRY_AFTER_S)
    # Same shape as the TOO_MANY_SESSIONS 429 on this endpoint.
    assert r.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": TOO_MANY_AUTH_FAILURES},
    }
    lines = _audit_lines(caplog)
    assert len(lines) == AUTH_FAIL_LIMIT_PER_MIN + 1
    assert all("via='mcp'" in line and "client='testclient'" in line for line in lines)
    assert "wrong-" not in caplog.text


def test_gateway_valid_key_is_not_throttled_after_a_storm(
    world: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    from tests.support.execution import KEYS

    caplog.set_level(logging.INFO, logger="mcprouter.audit")
    with TestClient(world["app"], base_url="http://127.0.0.1:8000") as c:  # type: ignore[arg-type]
        for i in range(AUTH_FAIL_LIMIT_PER_MIN + 1):
            c.post("/mcp", json=PING, headers={"Authorization": f"Bearer wrong-{i}"})
        before = len(_audit_lines(caplog))
        r = c.post(
            "/mcp",
            json=PING,
            headers={
                "Authorization": f"Bearer {KEYS['alice']}",
                "Accept": "application/json, text/event-stream",
            },
        )
    # Not a 401 (the credential was accepted) and not a 429 (a spent failure
    # budget never blocks a good key); the SDK's own answer is not our contract.
    assert r.status_code not in (401, 421, 429), r.text
    assert len(_audit_lines(caplog)) == before
    assert KEYS["alice"] not in caplog.text

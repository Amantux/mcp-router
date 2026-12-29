"""Live secret redaction: values registered after startup reach the one root
log scrubber in `mcprouter.logging` (no second sanitiser module)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

import mcprouter.logging as applog
from mcprouter.logging import (
    _MAX_REGISTERED_SECRETS,
    _MIN_SECRET_LEN,
    REDACTED,
    SecretRegistry,
    configure_logging,
    scrub,
    secret_values,
)
from mcprouter.settings import Settings

CANARY = "canary-admin-token-0123456789abcdef"
DB_PW = "canary-db-password-xyz"
RUNTIME = "runtime-canary-0123456789abcdef"


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> SecretRegistry:
    """A fresh registry installed as the module singleton for this test only."""
    fresh = SecretRegistry()
    monkeypatch.setattr(applog, "secret_registry", fresh)
    return fresh


def _settings(**kw: object) -> Settings:
    base: dict[str, object] = {
        "admin_token": CANARY,
        "database_url": f"postgresql+psycopg://u:{DB_PW}@db/x",
        "agent_keys": "bot:canary-agent-key-0123456789abcdef",
        "decision_api_key": "example-decision-key-placeholder",
    }
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def test_register_respects_the_minimum_length() -> None:
    reg = SecretRegistry()
    reg.register("x" * (_MIN_SECRET_LEN - 1))
    assert reg.snapshot() == ()
    at_floor = "y" * _MIN_SECRET_LEN
    reg.register(at_floor)
    assert reg.snapshot() == (at_floor,)


def test_cap_evicts_the_oldest_insertion() -> None:
    reg = SecretRegistry()
    values = [f"runtime-secret-{i:05d}" for i in range(_MAX_REGISTERED_SECRETS + 1)]
    for value in values:
        reg.register(value)
    snap = reg.snapshot()
    assert len(snap) == _MAX_REGISTERED_SECRETS
    assert values[0] not in snap  # oldest insertion evicted
    assert values[1] in snap and values[-1] in snap


def test_registry_is_add_only_and_idempotent() -> None:
    reg = SecretRegistry()
    first, second = "first-runtime-secret", "second-runtime-secret"
    reg.register(first)
    reg.register(second)
    reg.register(first)  # re-register: no duplicate, no eviction of `second`
    assert sorted(reg.snapshot()) == sorted([first, second])


def test_snapshot_is_longest_first() -> None:
    reg = SecretRegistry()
    for value in ("s" * 9, "s" * 31, "s" * 15):
        reg.register(value)
    assert [len(v) for v in reg.snapshot()] == [31, 15, 9]


def test_runtime_secret_is_redacted_after_configure(
    registry: SecretRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(_settings(log_format="json"))
    registry.register(RUNTIME)
    logging.getLogger("mcprouter.probe").warning("leaked %s here", RUNTIME)
    rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert RUNTIME not in rec["event"]
    assert rec["event"] == f"leaked {REDACTED} here"


def test_empty_registry_keeps_todays_redaction(
    registry: SecretRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    s = _settings(log_format="json")
    configure_logging(s)
    assert registry.snapshot() == ()
    message = f"token={CANARY} and plain words"
    logging.getLogger("mcprouter.probe").warning(message)
    rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    # Byte-identical to the pre-registry scrubber: same static tuple, same output.
    assert rec["event"] == scrub(message, secret_values(s))
    assert CANARY not in rec["event"] and "plain words" in rec["event"]


def test_startup_secrets_stay_redacted_when_the_registry_is_not_empty(
    registry: SecretRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(_settings(log_format="json"))
    registry.register(RUNTIME)
    logging.getLogger("mcprouter.probe").warning("startup=%s runtime=%s", CANARY, RUNTIME)
    rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    # The per-render merge is a union: registering a runtime secret must not
    # drop the tuple captured at configure_logging.
    assert rec["event"] == f"startup={REDACTED} runtime={REDACTED}"


def test_a_longer_runtime_secret_is_not_clobbered_by_a_static_prefix(
    registry: SecretRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    short = "startup-secret-0123456789"
    configure_logging(_settings(admin_token=short, log_format="json"))
    longer = f"{short}-with-suffix-abcdef"
    registry.register(longer)
    logging.getLogger("mcprouter.probe").warning("leak %s", longer)
    rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert rec["event"] == f"leak {REDACTED}"


def test_concurrent_register_and_snapshot() -> None:
    reg = SecretRegistry()

    def work(worker: int) -> None:
        for i in range(100):
            reg.register(f"concurrent-secret-{worker}-{i:04d}")
            reg.snapshot()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, range(4)))
    snap = reg.snapshot()
    assert len(snap) == 400 and len(set(snap)) == 400
    assert list(snap) == sorted(snap, key=len, reverse=True)


def test_importing_logging_from_those_modules_has_no_cycle() -> None:
    roots = [os.path.abspath(p or os.getcwd()) for p in sys.path]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(roots)}
    code = (
        "import mcprouter.discovery.credentials\n"
        "import mcprouter.api.routes_policy\n"
        "import mcprouter.discovery.config_import\n"
        "import mcprouter.logging as log\n"
        "assert log.secret_registry.snapshot() == ()\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]

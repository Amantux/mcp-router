"""MT-8 (migrations half): Alembic baseline, legacy bridge, steady-state boot,
concurrency, unknown revision, one-step downgrade (D5, P-601) — plus the
v0003 credential-at-rest data migration: plaintext rows are re-wrapped into
``env:1:<kid>:<fernet>`` envelopes, the upgrade is idempotent and resumable,
the downgrade decrypts back, and an unknown key id fails loud and curated.

Each test gets its OWN scratch database (`mcpr_mig_<pid>_<n>`) on the test
server, created and removed here, so schema surgery never touches the shared
test database.
"""

from __future__ import annotations

import logging
import threading

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from cryptography.fernet import Fernet
from sqlalchemy import URL, Engine, create_engine, event, make_url, text
from sqlalchemy.orm import Session

from mcprouter import migrate
from mcprouter.db import init_db
from mcprouter.discovery.credentials import get_env, set_env
from mcprouter.execution.models import SecurityBase
from mcprouter.migrations.versions import v0003_encrypt_credential_env as mig0003
from mcprouter.models import ALL_METADATA, Base
from mcprouter.secrets_at_rest import Codec, UnknownSecretsKey, kid_for
from mcprouter.settings import Settings
from tests.support.migrations import (
    PLAIN_ENV,
    _add_rows,
    _assert_enveloped,
    _KeyedSettings,
    _plain_rows,
    _raw_env_dict,
    _raw_env_text,
)

from .conftest import requires_db

pytestmark = requires_db

_DDL_PREFIXES = ("CREATE", "ALTER", "DROP", "UPDATE", "TRUNCATE", "COMMENT", "ANALYZE", "GRANT")


def _diff(eng: Engine) -> list[object]:
    with eng.connect() as c:
        ctx = MigrationContext.configure(
            c,
            opts={
                "compare_type": True,
                "compare_server_default": True,
                "include_object": migrate.include_object,
            },
        )
        # alembic accepts a sequence of MetaData at runtime; its stub says one.
        return list(compare_metadata(ctx, list(ALL_METADATA)))  # type: ignore[arg-type]


def _revision(eng: Engine) -> str | None:
    with eng.connect() as c:
        return migrate.current_revision(c)


def _valid_indexes(eng: Engine) -> set[str]:
    with eng.connect() as c:
        return set(
            c.execute(
                text(
                    "SELECT cl.relname FROM pg_index i JOIN pg_class cl ON cl.oid = i.indexrelid"
                    " WHERE i.indisvalid"
                )
            ).scalars()
        )


def _build_legacy(eng: Engine) -> None:
    """A database as an older create_all-era build left it: no alembic_version,
    no side tables, bridged columns missing, narrow id columns, no raw-SQL
    indexes, plus rows the bridge must backfill."""
    with eng.begin() as c:
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(eng)
    SecurityBase.metadata.create_all(eng)
    with eng.begin() as c:
        for stmt in (
            "ALTER TABLE mcp_tools DROP COLUMN title",
            "ALTER TABLE execution_records DROP COLUMN skill_id",
            "ALTER TABLE execution_records DROP COLUMN initiated_by",
            "ALTER TABLE execution_records DROP COLUMN route_request_id",
            "ALTER TABLE agent_principals DROP COLUMN max_skills",
            "ALTER TABLE policy_rules DROP COLUMN resource_kind",
            "ALTER TABLE duplicate_suggestions ALTER COLUMN tool_a_id TYPE VARCHAR(36)",
            "DROP TABLE route_feedback",
        ):
            c.execute(text(stmt))
        c.execute(
            text(
                "INSERT INTO agent_principals (id, agent_id, key_hash, enabled, max_tools,"
                " created_at) VALUES ('p1', 'alice', 'h', true, 5, now())"
            )
        )
        c.execute(
            text(
                "INSERT INTO policy_rules (id, agent_id, max_operation, requires_approval,"
                " created_at) VALUES ('r1', 'alice', 'read', false, now())"
            )
        )


def test_fresh_upgrade_head_matches_metadata(scratch: Engine) -> None:
    init_db(scratch)
    assert _revision(scratch) == migrate.head_revision() == "0003"
    assert _diff(scratch) == []
    assert migrate.MIGRATION_ONLY_INDEXES <= _valid_indexes(scratch)


def test_legacy_database_is_bridged_stamped_and_equal(scratch: Engine) -> None:
    _build_legacy(scratch)
    with scratch.connect() as c:
        assert migrate.schema_state(c) == "legacy"
    init_db(scratch)
    assert _revision(scratch) == "0003"
    assert _diff(scratch) == []
    assert migrate.MIGRATION_ONLY_INDEXES <= _valid_indexes(scratch)
    with scratch.connect() as c:
        assert c.execute(text("SELECT max_skills FROM agent_principals")).scalar() == 3
        assert c.execute(text("SELECT resource_kind FROM policy_rules")).scalar() == "tool"


def _statements_during(fn: object, needle: str) -> list[str]:
    seen: list[str] = []

    def listener(conn, cursor, statement, params, context, executemany):  # noqa: ANN001, ANN202
        if needle in statement:
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", listener)
    try:
        assert callable(fn)
        fn()
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    return seen


def _ddl_during(fn: object) -> list[str]:
    seen: list[str] = []

    def listener(conn, cursor, statement, params, context, executemany):  # noqa: ANN001, ANN202
        if statement.lstrip().upper().startswith(_DDL_PREFIXES):
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", listener)
    try:
        assert callable(fn)
        fn()
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    return seen


@pytest.mark.parametrize("start", ["fresh", "legacy"])
def test_second_boot_issues_zero_ddl(scratch: Engine, scratch_url: str, start: str) -> None:
    from mcprouter.api.app import create_app

    if start == "legacy":
        _build_legacy(scratch)
    settings = Settings(database_url=scratch_url)
    first = _ddl_during(lambda: create_app(settings, env={}))
    assert first, "the first boot must migrate"
    second = _ddl_during(lambda: create_app(settings, env={}))
    assert second == []
    # ...and takes no migration lock either (the at-head fast path).
    locks = _statements_during(lambda: create_app(settings, env={}), "pg_try_advisory_lock")
    assert locks == []


def test_concurrent_init_db_both_succeed(scratch_url: str) -> None:
    engines = [create_engine(scratch_url) for _ in range(2)]
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def boot(eng: Engine) -> None:
        try:
            barrier.wait()
            init_db(eng)
        except BaseException as exc:  # noqa: BLE001 — collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=boot, args=(e,)) for e in engines]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    try:
        assert errors == []
        assert _revision(engines[0]) == "0003"
        assert _diff(engines[0]) == []
    finally:
        for e in engines:
            e.dispose()


def test_unknown_revision_is_a_curated_fatal(
    scratch: Engine,
    scratch_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_db(scratch)
    with scratch.begin() as c:
        c.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    with pytest.raises(migrate.SchemaVersionError) as info:
        init_db(scratch)
    msg = str(info.value)
    assert msg.startswith("database schema is newer than this build")
    assert "9999" in msg
    password = make_url(scratch_url).password
    assert password and password not in msg and "postgresql" not in msg
    # The CLI reports it as FATAL with exit 1 (no traceback, no DSN).
    monkeypatch.setenv("MCPR_DATABASE_URL", scratch_url)
    assert migrate.main(["upgrade"]) == 1
    # Last line: an in-process root handler (E1's configure_logging, installed by
    # any earlier create_app) may have echoed alembic's INFO lines first.
    err = capsys.readouterr().err
    assert (
        err.strip().splitlines()[-1].startswith("FATAL: database schema is newer than this build")
    )
    assert password not in err


def test_downgrade_one_step_and_back(scratch: Engine) -> None:
    init_db(scratch)
    hnsw = {"ix_mcp_tools_embedding_hnsw", "ix_skills_embedding_hnsw"}
    assert hnsw <= _valid_indexes(scratch)
    # 0003 -> 0002: the credential-at-rest downgrade. No key configured in the
    # test environment, so it is a logged no-op and touches no index.
    assert migrate.downgrade(scratch, "-1") == "0002"
    assert hnsw <= _valid_indexes(scratch)
    # 0002 -> 0001: drops the HNSW indexes.
    assert migrate.downgrade(scratch, "-1") == "0001"
    assert not (hnsw & _valid_indexes(scratch))
    assert _revision(scratch) == "0001"
    init_db(scratch)
    assert _revision(scratch) == "0003"
    assert hnsw <= _valid_indexes(scratch)
    assert _diff(scratch) == []


@pytest.mark.parametrize("target", ["base", "-3"])
def test_downgrade_below_baseline_is_refused_before_anything_runs(
    scratch: Engine, target: str
) -> None:
    init_db(scratch)
    with pytest.raises(migrate.BaselineDowngradeRefused):
        migrate.downgrade(scratch, target)
    assert _revision(scratch) == "0003"  # nothing ran, not even 0002's downgrade
    assert {"ix_mcp_tools_embedding_hnsw"} <= _valid_indexes(scratch)


def test_invalid_leftover_index_is_rebuilt(scratch: Engine, scratch_url: str) -> None:
    """A failed CREATE INDEX CONCURRENTLY leaves an INVALID index that
    IF NOT EXISTS would skip; 0002 must drop and rebuild it."""
    init_db(scratch)
    migrate.downgrade(scratch, "-2")  # to the baseline: 0002's HNSW indexes are gone
    blocker = psycopg.connect(
        make_url(scratch_url).set(drivername="postgresql").render_as_string(hide_password=False)
    )
    builder = psycopg.connect(
        make_url(scratch_url).set(drivername="postgresql").render_as_string(hide_password=False),
        autocommit=True,
    )
    try:
        blocker.execute("LOCK TABLE mcp_tools IN ROW EXCLUSIVE MODE")  # an open writer
        builder.execute("SET lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            builder.execute(
                "CREATE INDEX CONCURRENTLY ix_mcp_tools_embedding_hnsw"
                " ON mcp_tools USING hnsw (embedding vector_cosine_ops)"
            )
    finally:
        blocker.rollback()
        blocker.close()
        builder.close()
    assert "ix_mcp_tools_embedding_hnsw" not in _valid_indexes(scratch)  # INVALID leftover
    init_db(scratch)
    assert _revision(scratch) == "0003"
    assert "ix_mcp_tools_embedding_hnsw" in _valid_indexes(scratch)


def test_side_table_only_database_takes_the_bridge(scratch: Engine) -> None:
    from mcprouter.eval.store import eval_metadata

    eval_metadata.create_all(scratch)
    with scratch.connect() as c:
        assert migrate.schema_state(c) == "legacy"
    init_db(scratch)
    assert _revision(scratch) == "0003"
    assert _diff(scratch) == []


def test_cli_upgrade_current_heads(
    scratch_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MCPR_DATABASE_URL", scratch_url)
    assert migrate.main(["current"]) == 0
    assert capsys.readouterr().out.strip() == "(none)"
    assert migrate.main([]) == 2  # no default command: a bare call never writes
    bare = capsys.readouterr()
    assert bare.out == ""
    assert "usage: python -m mcprouter.migrate" in bare.err
    assert "a subcommand is required" in bare.err
    assert migrate.main(["current"]) == 0  # ...so the bare call left the schema alone
    assert capsys.readouterr().out.strip() == "(none)"
    assert migrate.main(["upgrade"]) == 0
    assert capsys.readouterr().out.strip() == "0003"
    assert migrate.main(["heads"]) == 0
    assert capsys.readouterr().out.strip() == "0003"
    assert migrate.main(["downgrade", "-1"]) == 0
    assert capsys.readouterr().out.strip() == "0002"
    assert migrate.main(["downgrade", "base"]) == 1
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("FATAL: refusing to downgrade below the baseline")


def test_every_metadata_table_is_in_the_baseline() -> None:
    """ALL_METADATA is the one list: a table on a fifth MetaData would be
    invisible to migrations, init_db and test cleanup alike."""
    from mcprouter.migrations.versions import v0001_baseline  # noqa: F401 - importable

    tables = {t for md in ALL_METADATA for t in md.tables}
    assert {"app_settings", "approval_requests", "eval_results", "route_feedback"} <= tables
    assert len(ALL_METADATA) == 4


# Stand-in DSN password for the unreachable-server test below: the curated
# FATAL must echo neither it nor the host:port. Never a credential.
REDACTION_CANARY = "example-unreachable-dsn-value"


def test_cli_driver_error_prints_fatal_without_dsn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreachable server is a driver error, not one of the curated
    migration errors: the CLI must still end on a FATAL line (the entrypoint
    relies on it) and never echo the DSN or its password.

    The DSN is assembled from parts so the source never spells a URL with
    userinfo; the password stays a canary the FATAL must not echo."""
    dsn = URL.create(
        "postgresql+psycopg",
        username="mcprouter",
        password=REDACTION_CANARY,
        host="127.0.0.1",
        port=1,
        database="x",
    )
    monkeypatch.setenv("MCPR_DATABASE_URL", dsn.render_as_string(hide_password=False))
    assert migrate.main(["upgrade"]) == 1
    err = capsys.readouterr().err
    last = err.strip().splitlines()[-1]
    assert last.startswith("FATAL: database error during migration (")
    assert REDACTION_CANARY not in err and "127.0.0.1:1" not in err


# ---------------------------------------------------------------------------
# v0003: the credential-at-rest data migration (upgrade/downgrade).
#
# The database is parked at 0002 (the last schema-only revision) so the 0003
# upgrade/downgrade functions are what actually run; rows are inserted as
# plaintext like a pre-encryption deployment would have them.
# ---------------------------------------------------------------------------

NO_KEY_UPGRADE = "MCPR_SECRETS_KEY not set: credential rows left in plaintext"
NO_KEY_DOWNGRADE = "MCPR_SECRETS_KEY not set: credential rows left as-is"


def _park_at_0002(scratch: Engine) -> None:
    """init_db, then step back one revision so the 0003 functions are the
    ones under test (0003's upgrade already ran over an empty table)."""
    init_db(scratch)
    assert migrate.downgrade(scratch, "-1") == "0002"


def _migration_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The migration's own log lines. Alembic loads the revision file as its
    own module (bare ``v0003_...`` name), so match on the name fragment."""
    return [r.getMessage() for r in caplog.records if "v0003" in r.name]


def test_v0003_upgrade_encrypts_plaintext_rows(
    scratch: Engine, fernet_key: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Plaintext rows -> upgrade: the raw column carries the envelope, the
    plaintext is gone from it, and get_env round-trips the original dict."""
    _park_at_0002(scratch)
    sid = "bbbbbbbb-0000-4000-8000-000000000001"
    _plain_rows(scratch, sid)
    kid = kid_for(fernet_key)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        migrate.upgrade_to_head(scratch)

    assert _revision(scratch) == "0003"
    _assert_enveloped(_raw_env_text(scratch, sid), kid, *PLAIN_ENV.values())
    with Session(scratch) as s:
        assert get_env(s, sid) == PLAIN_ENV  # the loader decrypts the envelopes
    assert _migration_lines(caplog) == ["credential env: 1 row(s) re-wrapped, 0 skipped"]


def test_v0003_second_upgrade_writes_nothing(
    scratch: Engine, fernet_key: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Idempotence: rows already encrypted under the current key are skipped —
    the upgrade rewrites zero rows (raw column byte-identical before/after)."""
    _park_at_0002(scratch)
    sid = "bbbbbbbb-0000-4000-8000-000000000002"
    _plain_rows(scratch, sid)
    migrate.upgrade_to_head(scratch)  # first run: encrypts the row

    # Step back, rewrite the row through the loader (the app's encrypting
    # path), so the second upgrade run meets rows that already carry the
    # current kid and must skip every one of them.
    assert migrate.downgrade(scratch, "-1") == "0002"
    with Session(scratch) as s, s.begin():
        set_env(s, sid, dict(PLAIN_ENV))
    before = _raw_env_text(scratch, sid)
    assert f"env:1:{kid_for(fernet_key)}:" in before

    caplog.clear()
    with caplog.at_level(logging.INFO):
        migrate.upgrade_to_head(scratch)

    assert _revision(scratch) == "0003"
    assert _raw_env_text(scratch, sid) == before  # zero rows re-wrapped, byte-identical
    with Session(scratch) as s:
        assert get_env(s, sid) == PLAIN_ENV
    assert _migration_lines(caplog) == ["credential env: 0 row(s) re-wrapped, 1 skipped"]


def test_v0003_downgrade_restores_plaintext_and_reupgrade_reencrypts(
    scratch: Engine, fernet_key: str
) -> None:
    """The exact inverse: downgrade decrypts to the original plaintext, and a
    re-upgrade encrypts again (the round-trip)."""
    _park_at_0002(scratch)
    sid = "bbbbbbbb-0000-4000-8000-000000000003"
    _plain_rows(scratch, sid)
    kid = kid_for(fernet_key)

    migrate.upgrade_to_head(scratch)
    _assert_enveloped(_raw_env_text(scratch, sid), kid, *PLAIN_ENV.values())

    assert migrate.downgrade(scratch, "-1") == "0002"
    assert _raw_env_dict(scratch, sid) == PLAIN_ENV  # exact plaintext restored
    with Session(scratch) as s:
        assert get_env(s, sid) == PLAIN_ENV  # ...and readable without any envelope

    migrate.upgrade_to_head(scratch)  # re-upgrade: encrypted again
    assert _revision(scratch) == "0003"
    _assert_enveloped(_raw_env_text(scratch, sid), kid, *PLAIN_ENV.values())
    with Session(scratch) as s:
        assert get_env(s, sid) == PLAIN_ENV


def test_v0003_upgrade_without_a_key_is_a_logged_no_op(
    scratch: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No MCPR_SECRETS_KEY: exactly one log line, zero rows touched,
    byte-identical column."""
    _park_at_0002(scratch)
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)
    sid = "bbbbbbbb-0000-4000-8000-000000000004"
    _plain_rows(scratch, sid)
    before = _raw_env_text(scratch, sid)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        migrate.upgrade_to_head(scratch)

    assert _revision(scratch) == "0003"
    assert _raw_env_text(scratch, sid) == before  # byte-identical: nothing ran
    assert _migration_lines(caplog) == [NO_KEY_UPGRADE]  # one line, no value in it


def test_v0003_downgrade_without_a_key_is_a_logged_no_op(
    scratch: Engine,
    fernet_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The downgrade's no-key path is the same story: one line, rows as-is."""
    _park_at_0002(scratch)
    sid = "bbbbbbbb-0000-4000-8000-000000000005"
    _plain_rows(scratch, sid)
    migrate.upgrade_to_head(scratch)  # encrypted under fernet_key
    encrypted = _raw_env_text(scratch, sid)
    monkeypatch.delenv("MCPR_SECRETS_KEY", raising=False)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert migrate.downgrade(scratch, "-1") == "0002"

    assert _raw_env_text(scratch, sid) == encrypted  # still encrypted, untouched
    assert _migration_lines(caplog) == [NO_KEY_DOWNGRADE]


def test_v0003_unknown_key_id_fails_curated_and_keeps_committed_batches(
    scratch: Engine, fernet_key: str
) -> None:
    """A row under a kid the ring does not know: the upgrade fails with the
    curated UnknownSecretsKey message naming the kid; the batches before it
    stay committed (the re-run resumes) and the failing batch is untouched."""
    _park_at_0002(scratch)
    n = mig0003.BATCH_SIZE  # the real batch size: no patching, natural boundary
    # n plaintext rows fill batch 1; the foreign-key envelope sorts between
    # the last of batch 1's successor and the row after it, so batch 2 fails
    # on it while batch 1 is already committed.
    goods = [f"dddddddd-0000-4000-8000-{i:012d}" for i in range(1, n + 1)]
    bad = f"dddddddd-0000-4000-8000-{n + 1:012d}"
    extra = f"dddddddd-0000-4000-8000-{n + 2:012d}"  # same batch as bad, after it
    assert sorted([*goods, bad, extra]) == [*goods, bad, extra]
    _add_rows(scratch, {sid: dict(PLAIN_ENV) for sid in [*goods, extra]})
    foreign = Fernet.generate_key().decode()
    foreign_kid = kid_for(foreign)
    _add_rows(
        scratch,
        {bad: {"TOKEN": Codec.from_settings(_KeyedSettings(foreign)).encrypt_value("x")}},
    )
    bad_before = _raw_env_text(scratch, bad)
    kid = kid_for(fernet_key)

    with pytest.raises(UnknownSecretsKey) as caught:
        migrate.upgrade_to_head(scratch)

    msg = str(caught.value)
    assert foreign_kid in msg  # the curated message names the key id ...
    assert foreign not in msg and fernet_key not in msg  # ... and never a key
    assert _revision(scratch) == "0002"  # the revision did not advance
    # Batch 1 committed before the failure: resumable, not rolled back.
    for sid in (goods[0], goods[n - 1]):
        _assert_enveloped(_raw_env_text(scratch, sid), kid, *PLAIN_ENV.values())
    # No partial commit beyond earlier batches: the failing row and the row
    # after it are exactly as they were.
    assert _raw_env_text(scratch, bad) == bad_before
    assert _raw_env_dict(scratch, extra) == PLAIN_ENV

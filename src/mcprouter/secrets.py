"""Owner of the credential at-rest encryption format and the process key slot.

One format for the `mcp_server_credentials.env` column (JSON, ``dict[str, str]``):
an encrypted value is a JSON wrapper string

    {"v": 1, "ct": "<fernet token, urlsafe base64>"}

so the column type never changes and no schema migration is needed. Variable
NAMES pass through untouched. ``is_encrypted`` is the ONLY encrypted-check in
the codebase: a value is encrypted iff it parses as that wrapper shape — no
prefix tests, no heuristics anywhere else.

The key itself arrives through the settings registry (``MCPR_SECRETS_KEY`` /
``MCPR_SECRETS_KEY_FILE`` -> ``Settings.secrets_key``) and is installed once
per process with ``configure_key``; consumers read it with ``current_key()``.
Unset key = plaintext read-only mode: plaintext values still read, but an
encrypted value raises ``SecretsKeyError`` instead of being returned as
ciphertext. The codec itself never reads the process environment; the CLI
resolves configuration through ``Settings.from_env()`` like every other
entrypoint.

Operator CLI (this module's ``main``): ``python -m mcprouter.secrets
{status|encrypt|rollback}`` inspects and rolls the format out across stored
rows. It is the only code that rewrites stored rows outside the request paths,
and it never prints credential values, ciphertext, or key material.

Key-material discipline: the key is never printed, logged, or embedded in an
exception message. ``fingerprint`` gives a one-way short id for status output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet, InvalidToken

if TYPE_CHECKING:
    from sqlalchemy import Engine

__all__ = [
    "SecretsConfigError",
    "SecretsDecryptError",
    "SecretsError",
    "SecretsKeyError",
    "configure_key",
    "current_key",
    "decode_env",
    "encode_env",
    "fingerprint",
    "is_encrypted",
    "main",
]

# Wrapper format: integer version marker under "v", Fernet token under "ct".
_VERSION = 1
_V = "v"
_CT = "ct"
_FINGERPRINT_LEN = 12


class SecretsError(Exception):
    """Base for the curated credential-encryption errors."""


class SecretsKeyError(SecretsError):
    """An encrypted credential was found but no key is configured.

    The message always names MCPR_SECRETS_KEY (the variable the operator must
    set) and never contains key material.
    """


class SecretsDecryptError(SecretsError):
    """A wrapped credential could not be decrypted: wrong key, corrupt
    wrapper, or unknown version. Never falls back to returning the ciphertext
    as if it were plaintext; the message never contains key material."""


class SecretsConfigError(SecretsError):
    """MCPR_SECRETS_KEY is set but is not usable key material (not a Fernet
    key). Names the variable; never echoes the value."""


def _is_version(value: object) -> bool:
    """An integer version marker (bools are not versions)."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_encrypted(value: str) -> bool:
    """True iff ``value`` parses as the wrapper format: a JSON object with an
    integer version under ``"v"`` and a string ciphertext under ``"ct"``.

    The ONLY encrypted-check in the codebase. Any other string — a plaintext
    secret, unrelated JSON, a malformed wrapper — is False. ``decode_env``
    still refuses to pass a look-alike through as plaintext (it fails loudly
    instead), so a value that claims the format is never silently exposed.
    """
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    return _is_version(parsed.get(_V)) and isinstance(parsed.get(_CT), str)


def encode_env(env: dict[str, str], key: str | bytes) -> dict[str, str]:
    """Encrypt every value; keys pass through unchanged. The result is still
    ``dict[str, str]``, so the JSON column needs no schema change. Invalid key
    material fails with the (key-free) error from the Fernet constructor."""
    if not key:
        raise SecretsKeyError("cannot encrypt credentials: MCPR_SECRETS_KEY is not set")
    fernet = Fernet(key)
    return {
        name: json.dumps(
            {_V: _VERSION, _CT: fernet.encrypt(value.encode("utf-8")).decode("ascii")},
            separators=(",", ":"),
        )
        for name, value in env.items()
    }


def decode_env(env: dict[str, str], key: str | bytes | None) -> dict[str, str]:
    """Inverse of ``encode_env`` with dual-read: wrapped values are decrypted,
    plaintext values pass through unchanged (the migration window).

    ``key`` is the configured key material (``current_key()``); None or empty
    means unset. With no key, plaintext still reads (keyless read-only mode)
    but an encrypted value raises ``SecretsKeyError`` naming MCPR_SECRETS_KEY.
    A wrong key, a corrupt wrapper, or an unknown version raises
    ``SecretsDecryptError`` — never the ciphertext as if it were plaintext.
    """
    if not key:
        for name, value in env.items():
            if is_encrypted(value):
                raise SecretsKeyError(
                    f"credential for {name} is encrypted; "
                    "set MCPR_SECRETS_KEY to read stored credentials"
                )
        return dict(env)
    fernet = Fernet(key)
    out: dict[str, str] = {}
    for name, value in env.items():
        out[name] = value if not is_encrypted(value) else _decrypt_one(name, value, fernet)
    return out


def _decrypt_one(name: str, value: str, fernet: Fernet) -> str:
    """Decrypt one wrapper. Every failure is a curated ``SecretsDecryptError``
    naming the variable (not the value): the raw exception is never chained,
    so no library internals — and nothing that could carry key material — can
    escape into a log."""
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        raise SecretsDecryptError(f"credential for {name}: corrupt wrapper") from None
    if not isinstance(parsed, dict) or set(parsed) != {_V, _CT}:
        raise SecretsDecryptError(f"credential for {name}: corrupt wrapper") from None
    version = parsed[_V]
    if not _is_version(version) or version != _VERSION:
        raise SecretsDecryptError(
            f"credential for {name}: unsupported wrapper version {version!r}"
        ) from None
    try:
        return fernet.decrypt(parsed[_CT].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        # Wrong key, tampered token, or non-base64 payload: all unreadable.
        raise SecretsDecryptError(
            f"credential for {name}: cannot decrypt (wrong MCPR_SECRETS_KEY or corrupt data)"
        ) from None


def fingerprint(key: str | bytes) -> str:
    """Short one-way id of key material for status output: the first 12 hex
    chars of its sha256. Never the key itself; safe to print and log."""
    raw = key.encode("utf-8") if isinstance(key, str) else key
    return hashlib.sha256(raw).hexdigest()[:_FINGERPRINT_LEN]


# --- process key slot --------------------------------------------------------
# Plain module state, set once per process (create_app / CLI main wire
# Settings.secrets_key in here). No env reads, no validation, no caching.

_KEY: str | bytes | None = None


def configure_key(key: str | bytes | None) -> None:
    """Install the process key slot (None clears it: keyless read-only mode)."""
    global _KEY
    _KEY = key


def current_key() -> str | bytes | None:
    """The configured key material, or None when unset. Never raises: an
    unset key means plaintext read-only mode, not a crash."""
    return _KEY


# --- operator CLI: the at-rest rollout ----------------------------------------
# `python -m mcprouter.secrets {status|encrypt|rollback}`. Structure mirrors
# `mcprouter.migrate.main`: subcommand required (never default to a write),
# curated errors -> one `FATAL:` line on stderr + exit 1, DBAPIError mapped to
# its class name (exception text can carry the DSN), engine disposed in finally.
# The DB/ORM imports are function-local so importing the codec stays free of
# engine/ORM startup.

_STATUS_HELP = """\
Count credential rows and report whether the key is configured.

  encrypted  every stored value is in the encryption wrapper
  plaintext  any stored value is not (status exits 1 while any remain)
  empty      the env dict has no values: nothing to protect, counted apart,
             and reported by encrypt/rollback as "skipped empty"

Exit 0 when no plaintext rows remain (including zero rows), 1 otherwise, so
CI/ops can gate on it. Never prints credential values or the key — only the
key's sha256 fingerprint."""

_ROLLOUT_HELP = """\
Row rules: a row is encrypted when every stored value is in the wrapper format,
plaintext when any value is not, and empty (neither) when its env dict has no
values — empty rows are left untouched by encrypt and rollback.

Subcommands:
  status                            count rows; exit 0 when no plaintext remains
  encrypt [--dry-run] [--server ID] encrypt plaintext rows (verified per row)
  rollback --server ID | --all      restore plaintext (exactly one target)

Exit codes: 0 success, 1 curated or runtime failure (status: plaintext remains),
2 usage error."""


def _configured_key(raw: str, purpose: str | None) -> str:
    """Validate ``Settings.secrets_key``.

    ``purpose`` None is the read-only status view: an absent key is allowed
    (returns ""), but a present one is still validated so a typo cannot
    green-light the gate. Otherwise the key is required; errors name
    MCPR_SECRETS_KEY and never echo the value."""
    if not raw:
        if purpose is None:
            return ""
        raise SecretsKeyError(f"MCPR_SECRETS_KEY is not set; cannot {purpose}")
    try:
        Fernet(raw)
    except (TypeError, ValueError):
        raise SecretsConfigError("MCPR_SECRETS_KEY is not valid Fernet key material") from None
    return raw


def _cmd_status(engine: Engine, key: str) -> int:
    from sqlalchemy.orm import Session

    from mcprouter.discovery.credentials import stored_envs

    with Session(engine) as session:
        rows = stored_envs(session)
    encrypted = sum(1 for _, env in rows if env and all(is_encrypted(v) for v in env.values()))
    plaintext = sum(1 for _, env in rows if any(not is_encrypted(v) for v in env.values()))
    empty = len(rows) - encrypted - plaintext
    print(
        f"credentials: {len(rows)} row(s): {encrypted} encrypted, "
        f"{plaintext} plaintext, {empty} empty"
    )
    print(f"key: present (fingerprint {fingerprint(key)})" if key else "key: absent")
    return 0 if plaintext == 0 else 1


def _cmd_encrypt(engine: Engine, key: str, *, dry_run: bool, server: str | None) -> int:
    """Encrypt plaintext rows, one transaction per row.

    A row counts as migrated only after the value written to the database reads
    back, decrypts, and equals the original plaintext dict. Each row commits on
    its own so one bad row neither hides nor blocks the rest — the report names
    every outcome and a re-run is an idempotent no-op."""
    from sqlalchemy.orm import Session

    from mcprouter.discovery.credentials import set_env, stored_env, stored_envs

    outcomes: list[tuple[str, str]] = []
    with Session(engine) as session:
        if server is not None:
            raw = stored_env(session, server)
            if raw is None:
                raise SecretsError(f"no stored credentials for server {server!r}")
            targets = [(server, raw)]
        else:
            targets = stored_envs(session)
        for sid, raw in targets:
            if not raw:
                outcomes.append((sid, "skipped empty"))
                continue
            if all(is_encrypted(v) for v in raw.values()):
                outcomes.append((sid, "already encrypted"))
                continue
            try:
                plaintext = decode_env(raw, key)  # dual-read: mixed rows included
                if decode_env(encode_env(plaintext, key), key) != plaintext:
                    raise SecretsError("in-memory round-trip mismatch")
                if dry_run:
                    outcomes.append((sid, "would migrate"))
                    continue
                set_env(session, sid, plaintext)
                session.flush()
                session.expire_all()  # force a fresh read: verify what the DB holds
                stored = stored_env(session, sid)
                if stored is None or decode_env(stored, key) != plaintext:
                    raise SecretsError("round-trip verification failed")
                session.commit()
            except SecretsError as exc:
                session.rollback()  # this row only; earlier rows stay committed
                outcomes.append((sid, f"failed {exc}"))
                continue
            outcomes.append((sid, "migrated"))
        if dry_run:
            session.rollback()  # close the read transaction; nothing was written

    for sid, outcome in outcomes:
        print(f"{sid}: {outcome}")
    counts = {
        word: sum(1 for _, o in outcomes if o.startswith(word))
        for word in ("migrated", "already", "skipped", "failed")
    }
    plan = sum(1 for _, o in outcomes if o == "would migrate")
    if dry_run:
        print(
            f"encrypt --dry-run: {plan} would migrate, {counts['already']} already encrypted, "
            f"{counts['skipped']} empty, {counts['failed']} failed; nothing written"
        )
    else:
        print(
            f"encrypt: {counts['migrated']} migrated, {counts['already']} already encrypted, "
            f"{counts['skipped']} empty, {counts['failed']} failed"
        )
    return 1 if counts["failed"] else 0


def _cmd_rollback(engine: Engine, key: str, *, server: str | None) -> int:
    """Decrypt target rows back to plaintext in ONE transaction.

    Every targeted row is decoded and rewritten, then read back and compared,
    before the single commit — a failure anywhere rolls the whole invocation
    back, so there is never a half-rolled-back state. ``server`` None means
    --all (argparse enforces exactly one explicit target)."""
    from sqlalchemy.orm import Session

    from mcprouter.discovery.credentials import replace_stored_env, stored_env, stored_envs

    outcomes: list[tuple[str, str]] = []
    restored: list[tuple[str, dict[str, str]]] = []
    with Session(engine) as session:
        if server is not None:
            raw = stored_env(session, server)
            if raw is None:
                raise SecretsError(f"no stored credentials for server {server!r}")
            targets = [(server, raw)]
        else:
            targets = stored_envs(session)
        try:
            for sid, raw in targets:
                if not raw:
                    outcomes.append((sid, "skipped empty"))
                    continue
                if not any(is_encrypted(v) for v in raw.values()):
                    outcomes.append((sid, "already plaintext"))
                    continue
                try:
                    plaintext = decode_env(raw, key)
                except SecretsError as exc:
                    raise SecretsError(f"server {sid}: {exc}; nothing was rolled back") from None
                replace_stored_env(session, sid, plaintext)
                restored.append((sid, plaintext))
                outcomes.append((sid, "restored"))
            session.flush()
            session.expire_all()
            for sid, plaintext in restored:
                if stored_env(session, sid) != plaintext:
                    raise SecretsError(
                        f"server {sid}: post-write verification failed; nothing was rolled back"
                    )
            session.commit()
        except SecretsError:
            session.rollback()
            raise

    for sid, outcome in outcomes:
        print(f"{sid}: {outcome}")
    already = sum(1 for _, o in outcomes if o == "already plaintext")
    empty = sum(1 for _, o in outcomes if o == "skipped empty")
    print(f"rollback: {len(restored)} restored, {already} already plaintext, {empty} empty")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mcprouter.secrets",
        description="Inspect and roll the credential at-rest encryption "
        "(MCPR_SECRETS_KEY, MCPR_DATABASE_URL).",
        epilog=_ROLLOUT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser(
        "status", help="count encrypted/plaintext/empty credential rows", description=_STATUS_HELP
    )
    enc = sub.add_parser(
        "encrypt",
        help="encrypt stored plaintext credentials (idempotent; verified per row)",
        description="Encrypt stored plaintext credentials with MCPR_SECRETS_KEY. Each row is "
        "written, read back, decrypted and compared before it counts as migrated.",
    )
    enc.add_argument(
        "--dry-run", action="store_true", help="encode+verify in memory, write nothing"
    )
    enc.add_argument("--server", metavar="ID", help="only this server id (default: every row)")
    rb = sub.add_parser(
        "rollback",
        help="restore plaintext credentials (explicit target required)",
        description="Decrypt stored credentials back to plaintext in one transaction; the commit "
        "happens only after every targeted row decodes and verifies.",
    )
    rb.add_argument("--server", metavar="ID", help="only this server id")
    rb.add_argument("--all", action="store_true", help="every credential row")
    args = parser.parse_args(argv)

    if args.cmd is None:
        # Never default to a write: every subcommand must be asked for.
        parser.print_usage(sys.stderr)
        print("error: a subcommand is required (status, encrypt, rollback)", file=sys.stderr)
        return 2
    if args.cmd == "rollback" and (args.server is None) == (not args.all):
        # A rollback target must be explicit: no --server, no --all -> usage.
        rb.print_usage(sys.stderr)
        print("error: rollback requires exactly one of --server ID or --all", file=sys.stderr)
        return 2

    from sqlalchemy.exc import DBAPIError

    from mcprouter.db import make_engine
    from mcprouter.settings import Settings

    try:
        settings = Settings.from_env()
        if args.cmd == "status":
            key = _configured_key(settings.secrets_key, None)
        elif args.cmd == "encrypt":
            key = _configured_key(settings.secrets_key, "encrypt credentials")
            configure_key(key)  # set_env encrypts with the process key
        else:
            key = _configured_key(settings.secrets_key, "roll back credentials")
    except (SecretsError, ValueError) as exc:
        # Settings.from_env names the offending variable and never its value.
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1

    engine = make_engine(settings)
    try:
        if args.cmd == "status":
            return _cmd_status(engine, key)
        if args.cmd == "encrypt":
            return _cmd_encrypt(engine, key, dry_run=args.dry_run, server=args.server)
        return _cmd_rollback(engine, key, server=args.server)
    except SecretsError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1
    except DBAPIError as exc:
        # Driver/server failures: exception text can carry the DSN, so only the
        # class name is shown. The entrypoint promises a FATAL line.
        print(
            f"FATAL: database error while reading credentials ({type(exc).__name__}); "
            "see docs/upgrade.md",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())

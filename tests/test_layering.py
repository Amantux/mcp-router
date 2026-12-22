"""MT-8 (layering half): nothing below the API layer imports `mcprouter.api`,
and the `api/deps_auth.py` façade keeps every pre-move name (P-607, D10)."""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "mcprouter"

# Pending switches owned by other fences; each entry is a debt with an owner.
# Delete the entry when the owner switches the import (the test then guards it).
PENDING: dict[str, str] = {
    # Permanent by design (P-206): a re-export façade over mcprouter.api so old
    # imports keep resolving (pinned by test_rest_gaps_acting); no src imports it.
    "registry/api_deps.py": "E2 (P-206): deprecated re-export façade of api/deps.py",
}

# The composition root is allowed to import the API layer by definition.
COMPOSITION = {"api"}

# Every name `mcprouter.api.deps_auth` defined or imported before the move.
FACADE_NAMES = frozenset(
    {
        "ADMIN_TOKEN_ENV", "AgentKeysConfigError", "AgentPrincipal", "Any",
        "AuthenticationError", "DEV_AGENT_ID", "HTTPException", "MAX_KEY_LEN", "Mapping",
        "Request", "SecurityConfig", "Session", "Settings", "_AGENT_ID_RE", "_KEY_RE",
        "_dev_lock", "_dev_mode_active", "_dev_warned", "_match_principal",
        "_reset_dev_warning_for_tests", "_security", "_unauthorized", "_warn_dev_once",
        "annotations", "bootstrap_principals", "check_admin", "configure_security",
        "dataclass", "dev_principal", "func", "generate_key", "get_principal", "hash_key",
        "hashlib", "hmac", "is_admin_bearer", "log", "logging", "parse_agent_keys",
        "parse_bearer", "re", "require_admin", "resolve_principal", "secrets",
        "security_of", "select", "sessionmaker", "threading",
    }
)  # fmt: skip


def _package_of(path: Path) -> list[str]:
    parts = ["mcprouter", *path.relative_to(SRC).with_suffix("").parts]
    return parts if path.name == "__init__.py" else parts[:-1]


def _absolute(node: ast.ImportFrom, path: Path) -> str:
    if node.level == 0:
        return node.module or ""
    base = _package_of(path)
    base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
    return ".".join([*base, *([node.module] if node.module else [])])


def _is_api(mod: str) -> bool:
    return mod == "mcprouter.api" or mod.startswith("mcprouter.api.")


def _api_imports(path: Path, source: str | None = None) -> list[str]:
    """Every `mcprouter.api...` import in the file: top-level or function-local,
    absolute or relative, and importlib/__import__ calls with a literal name."""
    found: list[str] = []
    text = path.read_text() if source is None else source
    for node in ast.walk(ast.parse(text, str(path))):
        if (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _is_api(node.args[0].value)
            and (getattr(node.func, "attr", None) or getattr(node.func, "id", None))
            in {"import_module", "__import__"}
        ):
            found.append(f"{node.lineno}: dynamic import {node.args[0].value}")
        if isinstance(node, ast.ImportFrom):
            mod = _absolute(node, path)
            if mod == "mcprouter" and any(a.name == "api" for a in node.names):
                found.append(f"{node.lineno}: from mcprouter import api")
            elif _is_api(mod):
                found.append(f"{node.lineno}: from {mod} import ...")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "mcprouter.api" or a.name.startswith("mcprouter.api."):
                    found.append(f"{node.lineno}: import {a.name}")
    return found


def _offenders() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.split("/", 1)[0] in COMPOSITION:
            continue
        hits = _api_imports(path)
        if hits:
            out[rel] = hits
    return out


def test_no_lower_layer_imports_the_api_layer() -> None:
    offenders = {k: v for k, v in _offenders().items() if k not in PENDING}
    assert offenders == {}, (
        "modules outside mcprouter/api import mcprouter.api (import from mcprouter.auth "
        f"or move the code up): {offenders}"
    )


def test_pending_allowlist_has_no_stale_entries() -> None:
    stale = sorted(set(PENDING) - set(_offenders()))
    assert stale == [], f"remove from PENDING (no longer imports mcprouter.api): {stale}"


AUTH_MAY_IMPORT = {"mcprouter.auth", "mcprouter.models", "mcprouter.settings"}


def test_auth_core_imports_only_models_and_settings() -> None:
    """auth/ sits under execution/policy/gateway; importing them would cycle."""
    for path in sorted((SRC / "auth").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                mod = _absolute(node, path)
            elif isinstance(node, ast.Import):
                mod = node.names[0].name
            else:
                continue
            if mod.startswith("mcprouter"):
                assert any(mod == a or mod.startswith(a + ".") for a in AUTH_MAY_IMPORT), (
                    f"{path.name}: {mod}"
                )


def test_layering_scanner_sees_relative_and_dynamic_imports() -> None:
    probe = (
        "from ..api import deps_auth\n"
        "from ..api.deps_auth import require_admin\n"
        "import importlib\n"
        "importlib.import_module('mcprouter.api.deps_auth')\n"
        "from .ratelimit import SlidingWindowLimiter\n"
    )
    hits = _api_imports(SRC / "execution" / "probe.py", probe)
    assert len(hits) == 3, hits


def test_auth_core_has_no_fastapi_or_api_dependency() -> None:
    for path in sorted((SRC / "auth").rglob("*.py")):
        tree = ast.parse(path.read_text())
        mods = {
            n.module
            for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and n.module is not None
        } | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not {m for m in mods if m.split(".")[0] in {"fastapi", "starlette"}}, path
        assert _api_imports(path) == [], path


def test_deps_auth_facade_keeps_every_name() -> None:
    import mcprouter.api.deps_auth as facade

    missing = sorted(n for n in FACADE_NAMES if not hasattr(facade, n))
    assert missing == []
    current = {n for n in vars(facade) if not n.startswith("__")} | {"_dev_warned"}
    # Same member count as before the move: one helper alias (_config) stands in
    # for _dev_warned, which is now served live by the module __getattr__.
    assert len(current - {"_config"}) == len(FACADE_NAMES)


def test_dev_warning_flag_is_live_through_the_facade() -> None:
    import mcprouter.api.deps_auth as facade
    from mcprouter.auth import config

    facade._reset_dev_warning_for_tests()
    assert facade._dev_warned is False
    config.warn_dev_once()
    assert facade._dev_warned is True
    facade._reset_dev_warning_for_tests()


@pytest.mark.parametrize(
    ("name", "core_name"),
    [
        ("SecurityConfig", "SecurityConfig"),
        ("resolve_principal", "resolve_principal"),
        ("hash_key", "hash_key"),
        ("DEV_AGENT_ID", "DEV_AGENT_ID"),
        # Old private façade spellings bound to the core's public names.
        ("_dev_mode_active", "dev_mode_active"),
        ("_warn_dev_once", "warn_dev_once"),
        ("_reset_dev_warning_for_tests", "reset_dev_warning"),
        ("_dev_lock", "dev_warning_lock"),
        ("_match_principal", "match_principal"),
        ("_AGENT_ID_RE", "AGENT_ID_RE"),
        ("_KEY_RE", "KEY_RE"),
    ],
)
def test_facade_names_are_the_auth_core_objects(name: str, core_name: str) -> None:
    import mcprouter.api.deps_auth as facade
    import mcprouter.auth.config as c
    import mcprouter.auth.keys as k
    import mcprouter.auth.principals as p

    core = next(getattr(m, core_name) for m in (c, k, p) if hasattr(m, core_name))
    assert getattr(facade, name) is core


def _private_cross_package_imports() -> list[str]:
    """`from <other package> import _name` anywhere in src. A module may bind a
    private name from a sibling in its OWN package (the routes_skills façade);
    across packages only public names are imported (aliasing one to an old
    private spelling, as the deps_auth façade does, is fine)."""
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        own = ".".join(_package_of(path))
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = _absolute(node, path)
            if not mod.startswith("mcprouter"):
                continue
            pkg = (
                mod.rpartition(".")[0]
                if (SRC.parent / (mod.replace(".", "/") + ".py")).exists()
                else mod
            )
            private = [
                a.name for a in node.names if a.name.startswith("_") and not a.name.startswith("__")
            ]
            if private and pkg != own:
                rel = path.relative_to(SRC).as_posix()
                found.append(f"{rel}:{node.lineno} from {mod} import {', '.join(private)}")
    return found


def test_no_private_name_is_imported_across_packages() -> None:
    assert _private_cross_package_imports() == []


# ---------------------------------------------------------------------------
# Credential env column layering: only discovery/credentials.py reads/writes
# ServerCredentialRecord.env; everything else goes through get_env/set_env.
# ---------------------------------------------------------------------------

MODELS_MODULE = "mcprouter.models"
RECORD_CLASS = "ServerCredentialRecord"

# Repo-root-relative paths. Migrations are globbed so a future revision is
# covered without editing this list; every entry must still resolve (see the
# staleness test). secrets_at_rest.py is deliberately absent: it only handles
# dicts, never the ORM record.
CREDENTIAL_ENV_ALLOWLIST = (
    "src/mcprouter/discovery/credentials.py",
    "src/mcprouter/migrations/versions/v000*.py",
    # The migration CLI reads the stored form only to decide whether a row
    # needs re-wrapping; it writes exclusively through set_env.
    "src/mcprouter/migrate.py",
)

_REPO_ROOT = SRC.parents[1]

_CREDENTIAL_TABLE = re.compile(r"\bmcp_server_credentials\b")
_ENV_COLUMN = re.compile(r"\benv\b")


def _dotted(node: ast.AST) -> str | None:
    """The dotted spelling of a Name/Attribute chain, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _credential_tokens(path: Path, tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """Local names for the class and aliases for the models module.

    Resolves ``from mcprouter.models import ServerCredentialRecord [as X]``,
    ``from mcprouter import models`` and ``import mcprouter.models [as m]``;
    import normalisation mirrors :func:`_absolute`.
    """
    class_names: set[str] = set()
    module_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = _absolute(node, path)
            for alias in node.names:
                bound = alias.asname or alias.name
                full = f"{mod}.{alias.name}" if mod else alias.name
                if full == f"{MODELS_MODULE}.{RECORD_CLASS}":
                    class_names.add(bound)
                elif full == MODELS_MODULE:
                    module_aliases[bound] = MODELS_MODULE
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == MODELS_MODULE and alias.asname:
                    module_aliases[alias.asname] = MODELS_MODULE
    return class_names, module_aliases


def _is_credential_class(
    node: ast.AST, class_names: set[str], module_aliases: dict[str, str]
) -> bool:
    if isinstance(node, ast.Name):
        return node.id in class_names
    dotted = _dotted(node)
    if dotted is None:
        return False
    head, _, rest = dotted.partition(".")
    if head in module_aliases:
        dotted = module_aliases[head] + (f".{rest}" if rest else "")
    return dotted == f"{MODELS_MODULE}.{RECORD_CLASS}"


def _mentions_credential_class(
    node: ast.AST, class_names: set[str], module_aliases: dict[str, str]
) -> bool:
    return any(_is_credential_class(sub, class_names, module_aliases) for sub in ast.walk(node))


def _is_credential_instance(
    node: ast.AST, class_names: set[str], module_aliases: dict[str, str]
) -> bool:
    """A call that yields a record (or records): constructor, ``session.get``,
    a query/select/scalars/execute, or a chained ``.first()``/``.scalar()``.

    Conservative on purpose: any call mentioning the class counts, because a
    missed read is worse than a binding that never touches ``.env``.
    """
    return isinstance(node, ast.Call) and _mentions_credential_class(
        node, class_names, module_aliases
    )


def _target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        return {name for elt in node.elts for name in _target_names(elt)}
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return set()


def _credential_record_bindings(
    path: Path, tree: ast.AST
) -> tuple[set[str], set[str], dict[str, str]]:
    """Names bound to a ServerCredentialRecord instance (or a collection of
    them), plus class aliases, reaching a fixpoint for loop variables and
    simple aliases.

    Catches construction, ``session.get``, query/select/scalars and imports in
    both ``from ... import`` and ``import ... as`` forms.
    """
    class_names, module_aliases = _credential_tokens(path, tree)
    records: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            value: ast.AST | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                targets, value = [node.target], node.iter
            elif isinstance(node, ast.comprehension):
                targets, value = [node.target], node.iter
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                targets, value = [node.optional_vars], node.context_expr
            if value is None:
                continue
            # `Alias = ServerCredentialRecord` makes Alias another class spelling.
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name)
                and _is_credential_class(value, class_names, module_aliases)
            ):
                name = node.targets[0].id
                if name not in class_names:
                    class_names.add(name)
                    changed = True
                continue
            if not (
                _is_credential_instance(value, class_names, module_aliases)
                or (isinstance(value, ast.Name) and value.id in records)
            ):
                continue
            for target in targets:
                for name in _target_names(target):
                    if name not in records:
                        records.add(name)
                        changed = True
    return records, class_names, module_aliases


def _is_credential_sql(value: str) -> bool:
    return bool(_CREDENTIAL_TABLE.search(value) and _ENV_COLUMN.search(value))


def _env_accesses(
    tree: ast.AST,
    record_names: set[str],
    class_names: set[str],
    module_aliases: dict[str, str],
) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "env":
            target = node.value
            bound = isinstance(target, ast.Name) and target.id in record_names
            if bound or _mentions_credential_class(target, class_names, module_aliases):
                found.append(f"{node.lineno}: .env on ServerCredentialRecord")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _is_credential_sql(node.value):
                found.append(f"{node.lineno}: mcp_server_credentials.env in SQL")
        elif isinstance(node, ast.JoinedStr):
            literal = "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            if _is_credential_sql(literal):
                found.append(f"{node.lineno}: mcp_server_credentials.env in SQL")
    return found


def _credential_env_hits(path: Path, source: str | None = None) -> list[str]:
    tree = ast.parse(path.read_text() if source is None else source, str(path))
    records, class_names, module_aliases = _credential_record_bindings(path, tree)
    return _env_accesses(tree, records, class_names, module_aliases)


def _credential_env_offenders() -> dict[str, list[str]]:
    """Credential env access outside the allowlist, keyed by repo-relative path."""
    offenders: dict[str, list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(_REPO_ROOT).as_posix()
        if any(fnmatch.fnmatchcase(rel, pattern) for pattern in CREDENTIAL_ENV_ALLOWLIST):
            continue
        hits = _credential_env_hits(path)
        if hits:
            offenders[rel] = hits
    return offenders


def test_only_the_credentials_loader_reads_the_credential_env_column() -> None:
    """Only discovery/credentials.py, the credential migrations and the
    migration CLI may read/write ServerCredentialRecord.env; everything else
    uses get_env/set_env."""
    offenders = _credential_env_offenders()
    assert offenders == {}, (
        "modules outside discovery/credentials.py, the credential migrations and the migration "
        "CLI read or write ServerCredentialRecord.env directly (use get_env/set_env from "
        f"mcprouter.discovery.credentials): {offenders}"
    )


def test_credential_env_scanner_sees_import_alias_and_query_forms() -> None:
    probe = (
        "from mcprouter.models import ServerCredentialRecord\n"
        "rec = ServerCredentialRecord(server_id='x', env={})\n"
        "print(rec.env)\n"
        "import mcprouter.models as m\n"
        "row = session.get(m.ServerCredentialRecord, 'x')\n"
        "print(row.env)\n"
        "rows = session.scalars(select(ServerCredentialRecord))\n"
        "for r in rows:\n"
        "    print(r.env)\n"
        "SQL = 'SELECT env FROM mcp_server_credentials'\n"
    )
    hits = _credential_env_hits(SRC / "api" / "probe.py", probe)
    assert len(hits) == 4, hits


def test_credential_env_allowlist_is_not_stale() -> None:
    """Every allowlisted path must exist, so deleting or renaming the loader
    fails loudly instead of quietly opening the gate."""
    stale = [
        pattern
        for pattern in CREDENTIAL_ENV_ALLOWLIST
        if not any(path.is_file() for path in _REPO_ROOT.glob(pattern))
    ]
    assert stale == [], (
        f"allowlisted paths no longer exist (remove from CREDENTIAL_ENV_ALLOWLIST): {stale}"
    )

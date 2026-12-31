"""The versioned, secret-free configuration transfer document (idea 351).

One document carries the parts of a router's configuration an operator wants to
recreate somewhere else — servers, skill sources, policy rules and principals —
and nothing that is a credential, an internal row id, a timestamp or a synced
artefact.

Export builds it from an EXPLICIT ALLOWLIST, field by field: no ORM row is ever
serialized, so a new column cannot leak by itself (``tests/test_config_export.py``
walks the document's key paths against a frozen set and fails on any addition).
Values that can carry a credential are replaced by a NAME (``envNames``) or by a
redacted form plus a flag saying something was withheld (``endpoint`` /
``endpointRedacted``, ``stdioCommand`` / ``commandRedacted``, ``location`` /
``locationRedacted``). A redacted command is deliberately visible as such: such a
server is skipped on import instead of being recreated silently wrong.

Two exports of unchanged configuration differ only in ``exportedAt``: every array
is sorted by its natural key, every list of strings is sorted, and the field order
is fixed by declaration order. ``exportedAt`` is ``datetime.now(UTC)``.

Read-only by construction — SELECTs on this module's few tables only: no
discovery call, no tool schema, no embedding, no skill body, no status or
last-sync timestamp. Policy rules reference their target by NAME (the server name
for ``resourceKind: tool``, the skill-source name for ``skill``), never by id.

Import is the inverse, and deliberately asymmetric: ``plan_import`` reads the
target and reports one decision per document object (create / update / skip /
conflict); ``apply_import`` plans FIRST, then writes inside ONE transaction. It
creates what is missing and restores reviewed tool classifications; it never
rewrites an existing server, skill source, policy rule or principal, never
creates a principal and never writes a credential. Any other difference is a
``conflict`` naming the differing fields, for the operator to resolve by hand:
a restore must not silently repoint an endpoint, clone a new repo or widen an
agent's access.

``api/routes_config.py`` is a thin shell over ``build_document``,
``plan_import`` and ``apply_import``; HTTP status mapping lives there.

CLI (``python -m mcprouter.config_transfer {export|import}``, ``main`` below):
the same three functions, so the file an operator carries to another host is
the document the API emits, field for field. ``import`` mirrors ``migrate``:
a dry run is the default and only ``--apply`` writes; an unusable file, a
conflict under ``--on-conflict abort`` and a database failure each name the
problem in one line and exit 1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from mcprouter.auth import DEV_AGENT_ID
from mcprouter.discovery import registry
from mcprouter.discovery.credentials import env_names
from mcprouter.discovery.registry import (
    InvalidRegistrationError,
    ServerRegistration,
    validate_registration,
)
from mcprouter.mcpclient.targets import TRANSPORTS
from mcprouter.models import (
    AgentPrincipal,
    MCPServerRecord,
    MCPToolRecord,
    PolicyRule,
    SkillSourceRecord,
)
from mcprouter.net_policy import redact_endpoint_parts
from mcprouter.registry.catalog import ClassificationUpdate, update_classification
from mcprouter.skills.sources import SourceError, validate_location

__all__ = [
    "REDACTED",
    "SCHEMA_VERSION",
    "ConfigDocument",
    "ConfigPolicyRule",
    "ConfigPrincipal",
    "ConfigReviewedTool",
    "ConfigServer",
    "ConfigSkillSource",
    "CredentialGap",
    "ImportApplyError",
    "ImportCounts",
    "ImportDecision",
    "ImportDocumentError",
    "ImportReport",
    "OnConflict",
    "apply_import",
    "build_document",
    "main",
    "plan_import",
    "redact_command",
]

SCHEMA_VERSION: Final[Literal[1]] = 1
#: What a credential-shaped argv element becomes.
REDACTED: Final = "<redacted>"


class _Wire(BaseModel):
    """camelCase on the wire. ``extra="forbid"``: this document is also the
    import input, so an unknown field is an error rather than silently dropped."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class ConfigReviewedTool(_Wire):
    """One tool of a server whose classification a human has reviewed."""

    name: str = Field(min_length=1, max_length=200)
    domain: str | None
    operation: str
    capabilities: list[str]
    tags: list[str]


class ConfigServer(_Wire):
    """One MCP server. ``endpoint``/``stdioCommand`` are the visible forms (one of
    them is null, by transport) and the ``*Redacted`` flags say whether anything
    was withheld from it; ``envNames`` is variable NAMES only."""

    name: str = Field(min_length=1, max_length=120)
    transport: str
    endpoint: str | None
    endpoint_redacted: bool
    stdio_command: list[str] | None
    command_redacted: bool
    enabled: bool
    env_names: list[str]
    reviewed_tools: list[ConfigReviewedTool]


class ConfigSkillSource(_Wire):
    """One skill source. ``location`` is the visible form (userinfo/query of a git
    URL never shows) and ``locationRedacted`` says whether anything was withheld."""

    name: str = Field(min_length=1, max_length=120)
    kind: str
    location: str
    location_redacted: bool
    git_ref: str | None
    enabled: bool
    sync_interval_s: int


class ConfigPolicyRule(_Wire):
    """One allow rule, targeting its server/skill source by NAME.

    ``server`` is set for ``resourceKind: tool`` and ``skillSource`` for ``skill``
    (the other is null); a null target means "any", as in the rule table.
    """

    agent_id: str = Field(min_length=1, max_length=120)
    resource_kind: str
    server: str | None
    skill_source: str | None
    tool_name: str | None = Field(default=None, max_length=200)
    max_operation: str
    requires_approval: bool


class ConfigPrincipal(_Wire):
    """One agent identity: its limits and enablement, never its id or key hash."""

    agent_id: str = Field(min_length=1, max_length=120)
    enabled: bool
    max_tools: int
    max_servers: int | None
    max_skills: int


class ConfigDocument(_Wire):
    """The whole document. ``schemaVersion`` is the contract for the reader: it is
    REQUIRED here, so a document without one is rejected instead of assumed."""

    schema_version: Literal[1]
    exported_at: datetime
    servers: list[ConfigServer]
    skill_sources: list[ConfigSkillSource]
    policy_rules: list[ConfigPolicyRule]
    principals: list[ConfigPrincipal]


# ------------------------------------------------------------- redaction
# A NAME whose words say it carries a credential: a flag ("--api-key", "-token",
# "--apiKey") or an UPPER_CASE assignment ("GITHUB_TOKEN"). Splitting on case and
# on non-alphanumerics keeps "monkey" or "keys-dir" from matching the whole name.
_NAME_PARTS = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])")
_CREDENTIAL_WORDS = frozenset({"token", "key", "secret", "password", "passwd", "credential"})

# A VALUE shaped like a live API token (OpenAI/Anthropic-style, GitHub, Slack),
# matched anywhere in an element so `VAR=sk-...` is caught too.
_CREDENTIAL_VALUE = re.compile(r"(?:sk-|gh[pousr]_|xox[abp]-)[A-Za-z0-9_-]{8,}")


def _names_a_credential(name: str) -> bool:
    return any(part.lower() in _CREDENTIAL_WORDS for part in _NAME_PARTS.split(name))


def redact_command(argv: list[str] | None) -> tuple[list[str] | None, bool]:
    """``argv`` with every credential-shaped element replaced by ``"<redacted>"``,
    and whether anything was replaced.

    Redacted: a flag whose name says it carries a credential (``--token``,
    ``--api-key``, ``--client-secret``, ``-password``), the element that follows
    such a flag, a ``NAME=value`` assignment whose name says the same, and any
    element containing a token-shaped literal (``sk-...``, ``ghp_...``,
    ``xox[bp]-...``). Positions are kept (one element in, one out) so an importer
    sees the shape it must re-supply.

    False positives are accepted: a redacted command makes its server skipped on
    import, which is safe, unlike a recreated server carrying a wrong command.
    ``None``/``[]`` pass through untouched.
    """
    if not argv:
        return argv, False
    out: list[str] = []
    withheld = False
    value_follows = False
    for arg in argv:
        if value_follows:  # the value of a credential flag
            value_follows = False
            withheld = True
            out.append(REDACTED)
            continue
        head, assigned, _ = arg.partition("=")
        named = head.startswith("-") or bool(assigned)  # a flag, or NAME=value
        if (named and _names_a_credential(head)) or _CREDENTIAL_VALUE.search(arg):
            withheld = True
            out.append(REDACTED)
            value_follows = head.startswith("-") and not assigned  # value is next
        else:
            out.append(arg)
    return out, withheld


# --------------------------------------------------------------- builders
def _reviewed_tools(session: Session, server_ids: list[str]) -> dict[str, list[ConfigReviewedTool]]:
    tools: dict[str, list[ConfigReviewedTool]] = {}
    if not server_ids:
        return tools
    rows = session.scalars(
        select(MCPToolRecord)
        .where(
            MCPToolRecord.server_id.in_(server_ids),
            MCPToolRecord.classification_reviewed.is_(True),
        )
        .order_by(MCPToolRecord.name)
    )
    for row in rows:
        tools.setdefault(row.server_id, []).append(
            ConfigReviewedTool(
                name=row.name,
                domain=row.domain,
                operation=row.operation,
                capabilities=sorted(row.capabilities or []),
                tags=sorted(row.tags or []),
            )
        )
    return tools


def _servers(session: Session) -> list[ConfigServer]:
    servers = list(session.scalars(select(MCPServerRecord).order_by(MCPServerRecord.name)))
    ids = [srv.id for srv in servers]
    names = env_names(session, ids)  # variable names only, one query
    reviewed = _reviewed_tools(session, ids)
    docs: list[ConfigServer] = []
    for srv in servers:
        endpoint, endpoint_dropped = redact_endpoint_parts(srv.endpoint)
        command, command_dropped = redact_command(srv.stdio_command)
        docs.append(
            ConfigServer(
                name=srv.name,
                transport=srv.transport,
                endpoint=endpoint,
                endpoint_redacted=endpoint_dropped,
                stdio_command=command,
                command_redacted=command_dropped,
                enabled=srv.enabled,
                env_names=sorted(names.get(srv.id, [])),
                reviewed_tools=reviewed.get(srv.id, []),
            )
        )
    return docs


def _skill_sources(session: Session) -> list[ConfigSkillSource]:
    docs: list[ConfigSkillSource] = []
    for src in session.scalars(select(SkillSourceRecord).order_by(SkillSourceRecord.name)):
        location, location_dropped = redact_endpoint_parts(src.location)
        docs.append(
            ConfigSkillSource(
                name=src.name,
                kind=src.kind,
                location=location or "",
                location_redacted=location_dropped,
                git_ref=src.git_ref,
                enabled=src.enabled,
                sync_interval_s=src.sync_interval_s,
            )
        )
    return docs


def _policy_rules(session: Session) -> list[ConfigPolicyRule]:
    """Rules with their target resolved to a NAME (ids never leave the database).

    A rule whose target id resolves to nothing is skipped: it matches nothing
    here (the policy engine looks it up by id), and emitting it with a null
    target would turn a dead rule into an "any" rule — a widening the export
    must never introduce.
    """
    server_names = {
        row[0]: row[1] for row in session.execute(select(MCPServerRecord.id, MCPServerRecord.name))
    }
    source_names = {
        row[0]: row[1]
        for row in session.execute(select(SkillSourceRecord.id, SkillSourceRecord.name))
    }
    docs: list[ConfigPolicyRule] = []
    for rule in session.scalars(select(PolicyRule)):
        skill = rule.resource_kind == "skill"
        target = (source_names if skill else server_names).get(rule.server_id or "")
        if rule.server_id is not None and target is None:
            continue  # dangling target: never re-exported as "any"
        docs.append(
            ConfigPolicyRule(
                agent_id=rule.agent_id,
                resource_kind=rule.resource_kind,
                server=None if skill else target,
                skill_source=target if skill else None,
                tool_name=rule.tool_name,
                max_operation=rule.max_operation,
                requires_approval=rule.requires_approval,
            )
        )
    docs.sort(
        key=lambda d: (
            d.agent_id,
            d.resource_kind,
            d.server or d.skill_source or "",
            d.tool_name or "",
            d.max_operation,
        )
    )
    return docs


def _principals(session: Session) -> list[ConfigPrincipal]:
    return [
        ConfigPrincipal(
            agent_id=p.agent_id,
            enabled=p.enabled,
            max_tools=p.max_tools,
            max_servers=p.max_servers,
            max_skills=p.max_skills,
        )
        for p in session.scalars(select(AgentPrincipal).order_by(AgentPrincipal.agent_id))
    ]


def build_document(session: Session) -> ConfigDocument:
    """The document for everything currently configured. Read-only: SELECTs only."""
    return ConfigDocument(
        schema_version=SCHEMA_VERSION,
        exported_at=datetime.now(UTC),
        servers=_servers(session),
        skill_sources=_skill_sources(session),
        policy_rules=_policy_rules(session),
        principals=_principals(session),
    )


# ---------------------------------------------------------------- import
#: How an apply treats conflicts: refuse the whole document, or write the clean
#: subset and leave the rest named in the report.
OnConflict = Literal["abort", "skip"]
ImportKind = Literal["server", "skillSource", "policyRule", "principal", "reviewedTool"]
ImportAction = Literal["create", "update", "skip", "conflict"]

_RULE_OPERATIONS: Final = frozenset({"read", "write", "execute"})
_TOOL_OPERATIONS: Final = frozenset({"read", "write", "execute", "unknown"})

# The reasons an operator has to act on, worded once (they reach the UI verbatim).
_SKIPPED_REDACTED = (
    "its endpoint or command was redacted in the export: register it again by hand "
    "and set its credentials"
)
_SKIPPED_NO_KEY = "no key in the export: create the agent and set its key, then re-run"
_SKIPPED_NO_TOOL = "tool not discovered yet"
_GAP_REDACTED = (
    "the export carries no credential values and its endpoint or command was redacted: "
    "set them by hand in the target"
)
_GAP_NAMES = "the export carries variable names only: set their values in the target"


class ImportDecision(_Wire):
    """What an import would do (dry run) or did (apply) to one document object."""

    kind: ImportKind
    key: str
    action: ImportAction
    reason: str | None = None
    fields: list[str] = Field(default_factory=list)


class ImportCounts(_Wire):
    """Decisions per action: a caller answers "would this write?" cheaply."""

    create: int
    update: int
    skip: int
    conflict: int


class CredentialGap(_Wire):
    """A document server whose credentials only the operator can supply."""

    server: str
    env_names: list[str]
    reason: str


class ImportReport(_Wire):
    """The dry-run or apply report. ``dryRun: false`` means the plan was executed."""

    schema_version: Literal[1]
    dry_run: bool
    on_conflict: OnConflict
    decisions: list[ImportDecision]
    counts: ImportCounts
    credentials_missing: list[CredentialGap]


class ImportDocumentError(ValueError):
    """The document cannot be imported as written (the API maps it to 422)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ImportApplyError(RuntimeError):
    """One object could not be written and the whole apply rolled back (mapped to
    a curated 500). It carries the kind and key only — never a document value."""

    def __init__(self, kind: str, key: str) -> None:
        super().__init__(f"{kind} {key!r} could not be imported; nothing was written")
        self.kind = kind
        self.key = key


# What an apply executes for one decision. The document object travels with it so
# the applier never re-reads the document (the plan is the single source).
@dataclass(frozen=True)
class _NewServer:
    want: ConfigServer


@dataclass(frozen=True)
class _NewSource:
    want: ConfigSkillSource


@dataclass(frozen=True)
class _NewRule:
    want: ConfigPolicyRule


@dataclass(frozen=True)
class _ToolUpdate:
    server: str
    want: ConfigReviewedTool


_Mutation = _NewServer | _NewSource | _NewRule | _ToolUpdate


@dataclass(frozen=True)
class _Op:
    decision: ImportDecision
    mutation: _Mutation | None = None


def _created(kind: ImportKind, key: str) -> ImportDecision:
    return ImportDecision(kind=kind, key=key, action="create")


def _skipped(kind: ImportKind, key: str, reason: str | None = None) -> ImportDecision:
    return ImportDecision(kind=kind, key=key, action="skip", reason=reason)


def _settled(kind: ImportKind, key: str, fields: list[str]) -> ImportDecision:
    """An object that exists: equal is a skip, any difference is a conflict."""
    if fields:
        return ImportDecision(kind=kind, key=key, action="conflict", fields=fields)
    return _skipped(kind, key)


# ------------------------------------------------------------ comparisons
# The fields each object is compared on. A redacted value is never comparable:
# the document cannot say what the target should hold, so it is a conflict.
def _server_fields(want: ConfigServer, have: MCPServerRecord) -> list[str]:
    fields: list[str] = []
    if want.transport != have.transport:
        fields.append("transport")
    if want.endpoint_redacted or want.endpoint != have.endpoint:
        fields.append("endpoint")
    if want.command_redacted or list(want.stdio_command or []) != list(have.stdio_command or []):
        fields.append("stdioCommand")
    if want.enabled != have.enabled:
        fields.append("enabled")
    return fields


def _source_fields(want: ConfigSkillSource, have: SkillSourceRecord) -> list[str]:
    fields: list[str] = []
    if want.kind != have.kind:
        fields.append("kind")
    if want.location_redacted or want.location != have.location:
        fields.append("location")
    if want.git_ref != have.git_ref:
        fields.append("gitRef")
    if want.enabled != have.enabled:
        fields.append("enabled")
    if want.sync_interval_s != have.sync_interval_s:
        fields.append("syncIntervalS")
    return fields


def _rule_fields(want: ConfigPolicyRule, have: PolicyRule) -> list[str]:
    fields: list[str] = []
    if want.max_operation != have.max_operation:
        fields.append("maxOperation")
    if want.requires_approval != have.requires_approval:
        fields.append("requiresApproval")
    return fields


def _principal_fields(want: ConfigPrincipal, have: AgentPrincipal) -> list[str]:
    fields: list[str] = []
    if want.enabled != have.enabled:
        fields.append("enabled")
    if want.max_tools != have.max_tools:
        fields.append("maxTools")
    if want.max_servers != have.max_servers:
        fields.append("maxServers")
    if want.max_skills != have.max_skills:
        fields.append("maxSkills")
    return fields


def _tool_fields(want: ConfigReviewedTool, have: MCPToolRecord) -> list[str]:
    fields: list[str] = []
    if want.domain != have.domain:
        fields.append("domain")
    if want.operation != have.operation:
        fields.append("operation")
    if sorted(want.capabilities) != sorted(have.capabilities or []):
        fields.append("capabilities")
    if sorted(want.tags) != sorted(have.tags or []):
        fields.append("tags")
    return fields


# ---------------------------------------------------------------- planning
def _registration(want: ConfigServer) -> ServerRegistration:
    """The registration a create uses: ``env`` is OMITTED (credential values are
    never in the document), and ``validate_registration`` is the one shape check."""
    if want.transport not in TRANSPORTS:
        raise ImportDocumentError(
            f"server {want.name!r}: transport must be one of " + ", ".join(TRANSPORTS)
        )
    stdio = want.transport == "stdio"
    reg = ServerRegistration(
        name=want.name,
        transport=want.transport,
        endpoint=None if stdio else want.endpoint,
        command=tuple(want.stdio_command) if stdio and want.stdio_command else None,
        enabled=want.enabled,
    )
    try:
        checked = validate_registration(reg)
    except InvalidRegistrationError as exc:
        raise ImportDocumentError(f"server {want.name!r}: {exc.message}") from None
    if checked.name != want.name:
        raise ImportDocumentError(f"server {want.name!r}: the name has surrounding whitespace")
    return reg


def _validated_source(want: ConfigSkillSource) -> None:
    try:
        validate_location(want.kind, want.location, want.git_ref)
    except SourceError as exc:
        raise ImportDocumentError(f"skillSource {want.name!r}: {exc}") from None


def _rule_key(agent_id: str, kind: str, target: str | None, tool_name: str | None) -> str:
    """The match key as one display string: null target/toolName read as ``*``."""
    return f"{agent_id}:{kind}:{target or '*'}:{tool_name or '*'}"


def _rules_by_key(
    session: Session, server_ids: dict[str, str], source_ids: dict[str, str]
) -> dict[tuple[str, str, str, str], PolicyRule]:
    """Existing rules keyed exactly like a document rule. A rule whose target id
    resolves to no name is unmatchable (a document can only name things)."""
    server_names = {sid: name for name, sid in server_ids.items()}
    source_names = {sid: name for name, sid in source_ids.items()}
    out: dict[tuple[str, str, str, str], PolicyRule] = {}
    for rule in session.scalars(select(PolicyRule)):
        kind = rule.resource_kind or "tool"
        if rule.server_id is None:
            target = None
        else:
            target = (source_names if kind == "skill" else server_names).get(rule.server_id)
            if target is None:
                continue
        out[(rule.agent_id, kind, target or "*", rule.tool_name or "*")] = rule
    return out


def _plan(session: Session, doc: ConfigDocument) -> tuple[list[_Op], list[CredentialGap]]:
    """One decision per document object, computed from reads only."""
    ops: list[_Op] = []

    # servers, each followed by its reviewed tools
    servers = {row.name: row for row in session.scalars(select(MCPServerRecord))}
    created_servers: set[str] = set()
    for srv in doc.servers:
        have = servers.get(srv.name)
        if srv.endpoint_redacted or srv.command_redacted:
            # Not comparable, and an absent one cannot be recreated faithfully.
            fields = [
                field
                for field, flag in (
                    ("endpoint", srv.endpoint_redacted),
                    ("stdioCommand", srv.command_redacted),
                )
                if flag
            ]
            if have is None:
                ops.append(_Op(_skipped("server", srv.name, _SKIPPED_REDACTED)))
            else:
                ops.append(
                    _Op(
                        ImportDecision(
                            kind="server", key=srv.name, action="conflict", fields=fields
                        )
                    )
                )
        elif have is None:
            _registration(srv)  # 422 on a shape the registry would reject
            ops.append(_Op(_created("server", srv.name), _NewServer(srv)))
            created_servers.add(srv.name)
        else:
            ops.append(_Op(_settled("server", srv.name, _server_fields(srv, have))))

        for tool in srv.reviewed_tools:
            key = f"{srv.name}/{tool.name}"
            tool_row = (
                None
                if have is None
                else session.scalar(
                    select(MCPToolRecord).where(
                        MCPToolRecord.server_id == have.id, MCPToolRecord.name == tool.name
                    )
                )
            )
            if tool_row is None:  # a refresh discovers the tool; then re-run
                ops.append(_Op(_skipped("reviewedTool", key, _SKIPPED_NO_TOOL)))
                continue
            fields = _tool_fields(tool, tool_row)
            if not fields:
                ops.append(_Op(_skipped("reviewedTool", key)))
            elif tool.operation not in _TOOL_OPERATIONS:
                raise ImportDocumentError(
                    f"reviewedTool {tool.name!r}: operation must be one of "
                    + ", ".join(sorted(_TOOL_OPERATIONS))
                )
            else:
                ops.append(
                    _Op(
                        ImportDecision(
                            kind="reviewedTool", key=key, action="update", fields=fields
                        ),
                        _ToolUpdate(srv.name, tool),
                    )
                )

    # skill sources
    sources = {row.name: row for row in session.scalars(select(SkillSourceRecord))}
    created_sources: set[str] = set()
    for src in doc.skill_sources:
        src_row = sources.get(src.name)
        if src.location_redacted:
            ops.append(
                _Op(
                    ImportDecision(
                        kind="skillSource",
                        key=src.name,
                        action="conflict",
                        fields=["location"],
                    )
                )
            )
        elif src_row is None:
            _validated_source(src)
            ops.append(_Op(_created("skillSource", src.name), _NewSource(src)))
            created_sources.add(src.name)
        else:
            ops.append(_Op(_settled("skillSource", src.name, _source_fields(src, src_row))))

    # policy rules: the target is a NAME that must resolve in the target database
    # or be created by this same document.
    principals = {row.agent_id: row for row in session.scalars(select(AgentPrincipal))}
    server_ids = {name: row.id for name, row in servers.items()}
    source_ids = {name: row.id for name, row in sources.items()}
    existing = _rules_by_key(session, server_ids, source_ids)
    doc_server_names = {s.name for s in doc.servers}
    doc_source_names = {s.name for s in doc.skill_sources}
    for rule in doc.policy_rules:
        if rule.resource_kind not in ("tool", "skill"):
            raise ImportDocumentError("policyRule resourceKind must be 'tool' or 'skill'")
        skill = rule.resource_kind == "skill"
        if (rule.server if skill else rule.skill_source) is not None:
            raise ImportDocumentError(
                "a policyRule names 'server' for tools and 'skillSource' for skills, not both"
            )
        if rule.max_operation not in _RULE_OPERATIONS:
            raise ImportDocumentError("policyRule maxOperation must be read, write or execute")
        if rule.agent_id != DEV_AGENT_ID and rule.agent_id not in principals:
            raise ImportDocumentError("agentId does not name a principal")
        target = rule.skill_source if skill else rule.server
        key = _rule_key(rule.agent_id, rule.resource_kind, target, rule.tool_name)
        known = source_ids if skill else server_ids
        creatable = created_sources if skill else created_servers
        in_doc = doc_source_names if skill else doc_server_names
        if target is not None and target not in known and target not in creatable:
            if target not in in_doc:
                raise ImportDocumentError(
                    f"policyRule names the {rule.resource_kind} target {target!r}, which is in "
                    "neither the document nor the database"
                )
            ops.append(_Op(_skipped("policyRule", key, f"its target {target!r} was not imported")))
            continue
        match = (rule.agent_id, rule.resource_kind, target or "*", rule.tool_name or "*")
        have_rule = existing.get(match)
        if have_rule is None:
            ops.append(_Op(_created("policyRule", key), _NewRule(rule)))
        else:
            ops.append(_Op(_settled("policyRule", key, _rule_fields(rule, have_rule))))

    # principals: never created (no key travels), never rewritten
    for prin in doc.principals:
        have_prin = principals.get(prin.agent_id)
        if have_prin is None:
            ops.append(_Op(_skipped("principal", prin.agent_id, _SKIPPED_NO_KEY)))
        else:
            ops.append(
                _Op(_settled("principal", prin.agent_id, _principal_fields(prin, have_prin)))
            )

    gaps = [
        CredentialGap(
            server=srv.name,
            env_names=sorted(srv.env_names),
            reason=_GAP_REDACTED if srv.endpoint_redacted or srv.command_redacted else _GAP_NAMES,
        )
        for srv in doc.servers
        if srv.env_names or srv.endpoint_redacted or srv.command_redacted
    ]
    return ops, gaps


def _report(
    doc: ConfigDocument,
    ops: list[_Op],
    gaps: list[CredentialGap],
    *,
    dry_run: bool,
    on_conflict: OnConflict,
) -> ImportReport:
    decisions = [op.decision for op in ops]
    return ImportReport(
        schema_version=doc.schema_version,
        dry_run=dry_run,
        on_conflict=on_conflict,
        decisions=decisions,
        counts=ImportCounts(
            create=sum(d.action == "create" for d in decisions),
            update=sum(d.action == "update" for d in decisions),
            skip=sum(d.action == "skip" for d in decisions),
            conflict=sum(d.action == "conflict" for d in decisions),
        ),
        credentials_missing=gaps,
    )


def plan_import(
    session: Session, doc: ConfigDocument, *, on_conflict: OnConflict = "abort"
) -> ImportReport:
    """What applying ``doc`` would do. Reads only: no row is written."""
    ops, gaps = _plan(session, doc)
    return _report(doc, ops, gaps, dry_run=True, on_conflict=on_conflict)


def apply_import(
    session: Session, doc: ConfigDocument, *, on_conflict: OnConflict = "abort"
) -> ImportReport:
    """Apply ``doc`` in one transaction, or write nothing.

    Plans first; under ``on_conflict="abort"`` a single conflict returns the
    report with zero writes. Otherwise it creates what is missing, updates
    reviewed classifications, and commits — any failure rolls the whole apply
    back. The caller's session must hold no uncommitted changes (the plan's read
    transaction is ended before the apply begins).
    """
    ops, gaps = _plan(session, doc)
    report = _report(doc, ops, gaps, dry_run=False, on_conflict=on_conflict)
    if report.counts.conflict and on_conflict == "abort":
        return report
    session.rollback()  # the plan's read transaction ends; the apply owns its own
    _apply_ops(session, ops)
    return report


def _mutate(
    session: Session,
    op: _Op,
    server_ids: dict[str, str],
    source_ids: dict[str, str],
) -> None:
    mutation = op.mutation
    if isinstance(mutation, _NewServer):
        row = registry.register_server(session, _registration(mutation.want))
        server_ids[mutation.want.name] = row.id
    elif isinstance(mutation, _NewSource):
        src = mutation.want
        source = SkillSourceRecord(
            name=src.name,
            kind=src.kind,
            location=src.location,
            git_ref=src.git_ref,
            enabled=src.enabled,
            sync_interval_s=src.sync_interval_s,
        )
        session.add(source)
        session.flush()  # its generated id is the target of this document's rules
        source_ids[src.name] = source.id
    elif isinstance(mutation, _NewRule):
        rule = mutation.want
        skill = rule.resource_kind == "skill"
        target = rule.skill_source if skill else rule.server
        ids = source_ids if skill else server_ids
        target_id = None if target is None else ids.get(target)
        if target is not None and target_id is None:  # defensive: the plan checked
            raise ImportApplyError(op.decision.kind, op.decision.key)
        session.add(
            PolicyRule(
                agent_id=rule.agent_id,
                resource_kind=rule.resource_kind,
                server_id=target_id,
                tool_name=rule.tool_name,
                max_operation=rule.max_operation,
                requires_approval=rule.requires_approval,
            )
        )
    elif isinstance(mutation, _ToolUpdate):
        want_tool = mutation.want
        server_id = server_ids.get(mutation.server)
        tool = (
            None
            if server_id is None
            else session.scalar(
                select(MCPToolRecord).where(
                    MCPToolRecord.server_id == server_id, MCPToolRecord.name == want_tool.name
                )
            )
        )
        if tool is None:  # defensive: the plan checked
            raise ImportApplyError(op.decision.kind, op.decision.key)
        update_classification(
            session,
            tool.id,
            ClassificationUpdate(
                fields={
                    "domain": want_tool.domain,
                    "operation": want_tool.operation,
                    "categories": list(want_tool.capabilities),
                    "tags": list(want_tool.tags),
                }
            ),
            actor="config-import",
        )


def _apply_ops(session: Session, ops: list[_Op]) -> None:
    """Run every create/update in ONE transaction; any failure rolls it back and
    becomes ``ImportApplyError`` naming the object being written."""
    current: ImportDecision | None = None
    try:
        with session.begin():
            server_ids = {row.name: row.id for row in session.scalars(select(MCPServerRecord))}
            source_ids = {row.name: row.id for row in session.scalars(select(SkillSourceRecord))}
            for op in ops:
                if op.mutation is None or op.decision.action not in ("create", "update"):
                    continue
                current = op.decision
                _mutate(session, op, server_ids, source_ids)
    except ImportApplyError:
        raise
    except Exception:  # noqa: BLE001 — boundary: the transaction already rolled back
        if current is None:  # pragma: no cover - nothing was attempted
            raise ImportApplyError("import", "document") from None
        raise ImportApplyError(current.kind, current.key) from None


# ------------------------------------------------------------------------ CLI
class _UnusableDocument(Exception):
    """A file this CLI refuses, worded as the one line the operator sees."""


def _dump(model: BaseModel) -> str:
    """The one serialization: camelCase aliases, sorted keys, two-space indent.

    ``mode="json"`` renders ``exportedAt`` as the ISO string the API emits, so
    the file and ``GET /api/v1/config/export`` are the same document text.
    """
    return json.dumps(model.model_dump(mode="json", by_alias=True), indent=2, sort_keys=True)


def _read_document(path: Path) -> ConfigDocument:
    """The document at ``path``, or ``_UnusableDocument`` naming what is wrong.

    Version first: a document from another build is refused before its shape is
    judged, so the message says the one thing the operator can act on. Messages
    carry a path, a version or a field name — never a document value.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise _UnusableDocument(f"{path}: no such file") from None
    except OSError as exc:
        raise _UnusableDocument(f"{path}: {exc.strerror or type(exc).__name__}") from None
    except json.JSONDecodeError as exc:
        raise _UnusableDocument(f"{path}: not JSON ({exc.msg} at line {exc.lineno})") from None
    if not isinstance(raw, dict):
        raise _UnusableDocument(f"{path}: a configuration document is a JSON object")
    version = raw.get("schemaVersion")
    if version != SCHEMA_VERSION:
        raise _UnusableDocument(
            f"{path}: schemaVersion {version!r} is not supported (this build reads {SCHEMA_VERSION})"
        )
    try:
        return ConfigDocument.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "document"
        raise _UnusableDocument(f"{path}: {where}: {first['msg']}") from None


def _with_session(work: Callable[[Session], int]) -> int:
    """One engine, one session, disposed in ``finally``: the shape ``migrate.main``
    uses. A driver failure becomes ONE ``FATAL:`` line naming the exception class
    only — the exception text can carry the DSN, so it is never printed.
    """
    from mcprouter.db import make_engine, make_session_factory
    from mcprouter.settings import Settings

    engine = make_engine(Settings.from_env())
    try:
        with make_session_factory(engine)() as session:
            return work(session)
    except DBAPIError as exc:
        print(
            f"FATAL: database error during config transfer ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()


def _export(session: Session, out: str | None) -> int:
    """``export [--out FILE]``: the document, to FILE or to stdout."""
    text = _dump(build_document(session)) + "\n"
    if out is None:
        sys.stdout.write(text)
        return 0
    try:
        Path(out).write_text(text, encoding="utf-8")
    except OSError as exc:
        print(f"FATAL: cannot write {out} ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(f"exported to {out}", file=sys.stderr)
    return 0


def _write_import(
    session: Session, path: Path, doc: ConfigDocument, *, apply: bool, on_conflict: OnConflict
) -> int:
    """Plan or apply ``doc`` and report it. The report is JSON on stdout; the
    human line saying whether anything was written is on stderr."""
    try:
        report = (
            apply_import(session, doc, on_conflict=on_conflict)
            if apply
            else plan_import(session, doc, on_conflict=on_conflict)
        )
    except ImportDocumentError as exc:
        print(f"error: {path}: {exc.message}", file=sys.stderr)
        return 1
    except ImportApplyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(_dump(report))
    if not apply:
        print("dry run: nothing was written; re-run with --apply to write", file=sys.stderr)
        return 0
    if report.counts.conflict and on_conflict == "abort":
        print(
            f"aborted: {report.counts.conflict} conflict(s); nothing was written", file=sys.stderr
        )
        return 1
    return 0


def _import(path: Path, *, apply: bool, on_conflict: OnConflict) -> int:
    """``import FILE [--apply] [--on-conflict abort|skip]``.

    Reads the file BEFORE opening a session, so an unusable document never
    touches the database.
    """
    try:
        doc = _read_document(path)
    except _UnusableDocument as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return _with_session(
        lambda session: _write_import(session, path, doc, apply=apply, on_conflict=on_conflict)
    )


def main(argv: Sequence[str] | None = None) -> int:
    """The operator's CLI: ``export`` writes the document, ``import`` plans or
    applies it. A dry run is the default — ``--apply`` is the only way to write.
    """
    parser = argparse.ArgumentParser(
        prog="python -m mcprouter.config_transfer",
        description=(
            "Export the secret-free configuration document, or import one create-only "
            "(MCPR_DATABASE_URL)."
        ),
    )
    sub = parser.add_subparsers(dest="cmd")
    exp = sub.add_parser("export", help="write the configuration document")
    exp.add_argument("--out", metavar="FILE", help="write to FILE instead of stdout")
    imp = sub.add_parser("import", help="plan an import (default), or write it with --apply")
    imp.add_argument("path", metavar="FILE")
    imp.add_argument(
        "--apply",
        action="store_true",
        help="write: create what is missing (without it this is a dry run)",
    )
    imp.add_argument(
        "--on-conflict",
        choices=get_args(OnConflict),
        default="abort",
        help="abort: refuse the document and write nothing (default); "
        "skip: write the clean subset and report the rest",
    )
    args = parser.parse_args(argv)
    if args.cmd is None:
        # Never default to a write: `import` must be asked for explicitly.
        parser.print_usage(sys.stderr)
        print("error: a subcommand is required (export, import)", file=sys.stderr)
        return 2

    if args.cmd == "import":
        return _import(Path(args.path), apply=args.apply, on_conflict=args.on_conflict)
    return _with_session(lambda session: _export(session, args.out))


if __name__ == "__main__":
    sys.exit(main())

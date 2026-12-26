"""Connection targets + point-of-use validation.

URLs are validated HERE, when a connector is built, not only where a server
is registered: registrations also arrive via config import and direct DB
writes (seed scripts, other subsystems) that bypass API validation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from mcprouter.mcpclient.errors import InvalidTargetError
from mcprouter.net_policy import ForbiddenAddressError, resolve_and_check

Transport = Literal["stdio", "streamable-http", "sse"]
TRANSPORTS: tuple[Transport, ...] = ("stdio", "streamable-http", "sse")

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_GLOB_CHARS = frozenset("*?[")


def validate_env_allowlist(names: object) -> tuple[str, ...]:
    """Validate a per-server router-environment allowlist.

    ``names`` is a list of EXACT variable names to copy from the router
    environment into a spawned stdio child (off by default). Wildcards/globs
    are refused (INSTALL.md: exact names you control, never a wildcard), as
    is the router's own ``MCPR_*`` namespace: a child must never be able to
    grant itself router secrets, even through an imported third-party config.
    """
    if names is None:
        return ()
    if not isinstance(names, list | tuple):
        raise InvalidTargetError("env allowlist must be a list of variable names")
    out: list[str] = []
    for name in names:
        if not isinstance(name, str) or not name:
            raise InvalidTargetError("env allowlist entries must be non-empty strings")
        if any(c in name for c in _GLOB_CHARS):
            raise InvalidTargetError(
                "env allowlist entries must be exact variable names, not wildcards"
            )
        if name.startswith("MCPR_"):
            raise InvalidTargetError("env allowlist must not grant router variables (MCPR_*)")
        if _ENV_NAME.fullmatch(name) is None:
            raise InvalidTargetError("env allowlist entries must be environment variable names")
        out.append(name)
    return tuple(out)


def validate_http_url(url: str) -> str:
    """Return ``url`` if it is an http(s) URL with a host and no userinfo that
    is not, and does not resolve to, a link-local/metadata address
    (net_policy; private LAN ranges stay allowed).

    Userinfo is refused because credentials in a URL leak into logs, caches
    and error messages; supply them via server-side credential storage.
    """
    if not isinstance(url, str) or not url.strip():
        raise InvalidTargetError("endpoint URL is required")
    if any(c in url for c in "\r\n\t ") or url != url.strip():
        raise InvalidTargetError("endpoint URL must not contain whitespace")
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        raise InvalidTargetError("endpoint URL is malformed") from None
    if parts.scheme not in ("http", "https"):
        raise InvalidTargetError("endpoint URL must use http or https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InvalidTargetError("endpoint URL must not contain credentials")
    if not parts.hostname:
        raise InvalidTargetError("endpoint URL must include a host")
    try:
        resolve_and_check(parts.hostname)
    except ForbiddenAddressError as exc:  # curated constant message
        raise InvalidTargetError(str(exc)) from None
    return url


@dataclass(frozen=True)
class ServerTarget:
    """Everything needed to reach one MCP server.

    ``env`` holds credentials: excluded from ``repr`` so it can never ride
    along into a log line or traceback by accident.
    """

    transport: Transport
    endpoint: str | None = None  # streamable-http / sse
    command: tuple[str, ...] | None = None  # stdio: argv
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    # Exact router variable NAMES copied into the stdio child (non-secret).
    env_allowlist: tuple[str, ...] = ()
    cwd: str | None = None

    def validated(self) -> ServerTarget:
        if self.transport not in TRANSPORTS:
            raise InvalidTargetError("unsupported transport")
        if self.transport == "stdio":
            if not self.command or not self.command[0].strip():
                raise InvalidTargetError("stdio server requires a command")
            if any("\x00" in part for part in self.command):
                raise InvalidTargetError("stdio command must not contain NUL bytes")
            for k, v in self.env.items():
                if not isinstance(k, str) or not isinstance(v, str) or "\x00" in k + v or "=" in k:
                    raise InvalidTargetError("stdio env must map names to string values")
            validate_env_allowlist(self.env_allowlist)
        else:
            if self.env_allowlist:
                raise InvalidTargetError("env allowlist applies only to stdio servers")
            validate_http_url(self.endpoint or "")
        return self

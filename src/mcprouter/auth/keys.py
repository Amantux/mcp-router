"""Credential formats: agent-key parsing, hashing, Bearer parsing (P-607 move).

The raw key is never stored, logged, or echoed in an error.
"""

from __future__ import annotations

import hashlib
import re
import secrets

MAX_KEY_LEN = 512
#: The one agent-id format: key parsing here and every REST `agentId`
#: field/query validator (api.acting, api.routes_policy) use this pattern.
AGENT_ID_PATTERN = r"^[A-Za-z0-9_.\-]{1,120}$"
AGENT_ID_RE = re.compile(AGENT_ID_PATTERN)
KEY_RE = re.compile(rf"^[\x21-\x7e]{{1,{MAX_KEY_LEN}}}$")  # printable ASCII, no spaces


class AgentKeysConfigError(ValueError):
    """Malformed MCPR_AGENT_KEYS. The message never contains key material."""


class AuthenticationError(Exception):
    """No valid credential. Curated message; maps to 401."""

    def __init__(self, message: str = "invalid or missing API key") -> None:
        super().__init__(message)
        self.message = message


def hash_key(raw: str) -> str:
    """SHA-256 hex — the ONE stored form of a credential (`AgentPrincipal.key_hash`).

    Deliberately a plain hash, not a password KDF: keys are machine-generated
    256-bit random tokens (never user-chosen), and every request looks its key
    up by this value. The CodeQL rule below targets low-entropy passwords.
    """
    # codeql[py/weak-sensitive-data-hashing]
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_key() -> str:
    return "mcpr_" + secrets.token_urlsafe(32)


def parse_agent_keys(spec: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for idx, raw in enumerate(p.strip() for p in spec.split(",")):
        if not raw:
            continue
        agent_id, sep, key = raw.partition(":")
        if not sep or not AGENT_ID_RE.match(agent_id) or not KEY_RE.match(key):
            raise AgentKeysConfigError(
                f"MCPR_AGENT_KEYS entry #{idx + 1} is malformed; expected 'agent_id:key' "
                "(agent_id [A-Za-z0-9_.-], key printable ASCII without spaces)"
            )
        if agent_id in seen:
            raise AgentKeysConfigError(f"MCPR_AGENT_KEYS lists agent '{agent_id}' twice")
        seen.add(agent_id)
        pairs.append((agent_id, key))
    return pairs


def parse_bearer(header: str | None) -> str | None:
    """None if absent; raises AuthenticationError if present but malformed."""
    if header is None:
        return None
    scheme, sep, token = header.partition(" ")
    if not sep or scheme.lower() != "bearer" or not KEY_RE.match(token):
        raise AuthenticationError()
    return token

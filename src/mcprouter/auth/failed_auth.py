"""Failed-authentication audit + per-client-IP throttle (A4-006).

One hook shared by the REST dependencies (`api.deps_auth`) and the MCP gateway
(`_AuthASGI`): every rejected credential writes exactly ONE ``auth.failed``
audit line and spends one unit of the caller-supplied ``auth`` budget, keyed by
client IP. The Nth failure in the window still answers 401; the next one is
answered 429 by the caller.

What the audit line may say: the socket peer IP (never a forwarding header), a
12-hex prefix of the SHA-256 of the presented credential (or ``-`` when none
was presented), and the transport. Never the credential, and never whether a
principal or key exists -- the fingerprint identifies a guessing pattern
without being usable as a credential (the stored value is a full sha256).

A valid credential never reaches this module, so a good key is never throttled.
"""

from __future__ import annotations

from mcprouter.auth.keys import AuthenticationError, hash_key, parse_bearer
from mcprouter.execution.ratelimit import KeyedLimiter
from mcprouter.registry.audit import audit

#: Curated 429 text (both surfaces); says nothing about any credential.
TOO_MANY_AUTH_FAILURES = "Too many failed authentication attempts; retry later."


def _fingerprint(header: str | None) -> str:
    """First 12 hex chars of the presented credential's sha256; ``-`` if none."""
    try:
        token = parse_bearer(header)
    except AuthenticationError:
        return "-"
    return "-" if token is None else hash_key(token)[:12]


def note_failed_auth(
    limiter: KeyedLimiter, client_ip: str | None, header: str | None, *, via: str
) -> bool:
    """Audit one failed authentication; True once this client IP's budget is spent.

    ``via`` is ``"rest"`` or ``"mcp"``. The caller answers 401 when False and
    429 (with a Retry-After) when True.
    """
    client = client_ip or "-"
    audit("auth.failed", client=client, fingerprint=_fingerprint(header), via=via)
    return not limiter.try_acquire(client)

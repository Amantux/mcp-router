"""Credential-at-rest envelope codec.

Envelopes are ``env:1:<kid>:<fernet token>``: a urlsafe-base64 Fernet token
prefixed with the id of the key that encrypted it. ``kid`` is the first 8 hex
chars of SHA-256 over the decoded key bytes, so a key can be identified without
storing or logging the key itself.

The module is named ``secrets_at_rest`` (not ``secrets``, which is a stdlib
module) and lives outside ``discovery`` because the API, the migration and the
CLI all share it.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "env:1:"

_HEX = frozenset("0123456789abcdef")
_KID_LEN = 8
_DUPLICATE_KID = "secrets key ring maps two keys to the same key id"


class SecretsError(Exception):
    """Base class for credential-at-rest errors.

    Messages are fixed and never contain a credential value, a token or a key.
    """


class MalformedEnvelope(SecretsError):
    """A string carries the envelope prefix but is not a well-formed envelope."""


class UnknownSecretsKey(SecretsError):
    """An envelope names a key id that is not in the key ring."""


class UndecryptableValue(SecretsError):
    """An envelope could not be decrypted, e.g. because its token was tampered with."""


def kid_for(key: str) -> str:
    """Return the public key id: first 8 hex chars of SHA-256 over the key bytes."""
    return hashlib.sha256(base64.urlsafe_b64decode(key)).hexdigest()[:_KID_LEN]


class _Settings(Protocol):
    @property
    def secrets_key(self) -> str | None: ...

    @property
    def secrets_old_keys(self) -> tuple[str, ...]: ...


class Codec:
    """Encrypts and decrypts credential values with a Fernet key ring.

    ``ring`` maps key ids to keys. ``current_kid`` names the key used for new
    encryption; other ring entries are decrypt-only during rotation.
    """

    def __init__(self, ring: Mapping[str, str], current_kid: str) -> None:
        self._keys: dict[str, str] = {}
        for kid, key in ring.items():
            if kid in self._keys:
                raise SecretsError(_DUPLICATE_KID)
            self._keys[kid] = key
        if self._keys and current_kid not in self._keys:
            raise SecretsError("current secrets key id is not in the key ring")
        self._current_kid = current_kid
        self._fernets = {kid: Fernet(key) for kid, key in self._keys.items()}

    @classmethod
    def plaintext(cls) -> Codec:
        """The no-key instance: encryption and decryption are the identity."""
        return cls({}, "")

    @classmethod
    def from_settings(cls, settings: _Settings) -> Codec:
        """Build from ``secrets_key`` (current) and ``secrets_old_keys`` (decrypt-only)."""
        if not settings.secrets_key:
            return cls.plaintext()
        ring: dict[str, str] = {}
        for key in (settings.secrets_key, *settings.secrets_old_keys):
            kid = kid_for(key)
            if kid in ring and ring[kid] != key:
                raise SecretsError(_DUPLICATE_KID)
            ring[kid] = key
        return cls(ring, kid_for(settings.secrets_key))

    @property
    def at_rest(self) -> str:
        """``'encrypted'`` with a key configured, otherwise ``'plaintext'``."""
        return "encrypted" if self._keys else "plaintext"

    def current_kid(self) -> str:
        """Key id used for new encryption (empty for the plaintext codec)."""
        return self._current_kid

    def encrypt_value(self, value: str) -> str:
        """Wrap a plaintext value in an envelope. Identity for the plaintext codec."""
        if not self._keys:
            return value
        token = self._fernets[self._current_kid].encrypt(value.encode("utf-8")).decode("ascii")
        return f"{PREFIX}{self._current_kid}:{token}"

    def decrypt_value(self, value: str) -> str:
        """Unwrap an envelope; non-envelopes pass through unchanged."""
        if not isinstance(value, str) or not value.startswith(PREFIX):
            return value
        parts = value.split(":", 3)
        if len(parts) != 4 or not _is_kid(parts[2]):
            raise MalformedEnvelope("credential envelope is malformed")
        kid, token = parts[2], parts[3]
        fernet = self._fernets.get(kid)
        if fernet is None:
            raise UnknownSecretsKey(
                f"unknown secrets key id {kid}; add it to MCPR_SECRETS_OLD_KEYS "
                "or run the reencrypt command"
            )
        try:
            return fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            raise UndecryptableValue(
                f"credential value for key id {kid} could not be decrypted"
            ) from None

    def encrypt_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """Encrypt every value, preserving keys and ordering."""
        return {key: self.encrypt_value(value) for key, value in env.items()}

    def decrypt_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """Decrypt every envelope value, preserving keys, ordering and length."""
        return {key: self.decrypt_value(value) for key, value in env.items()}

    def needs_reencrypt(self, env: Mapping[str, str]) -> bool:
        """True when any value is plaintext or is encrypted with a non-current key."""
        for value in env.values():
            if not isinstance(value, str) or not value.startswith(PREFIX):
                return True
            parts = value.split(":", 3)
            if len(parts) != 4 or parts[2] != self._current_kid:
                return True
        return False


def _is_kid(kid: str) -> bool:
    return len(kid) == _KID_LEN and all(char in _HEX for char in kid)


_codec: Codec | None = None


def configure(codec: Codec) -> None:
    """Install the process-wide codec."""
    global _codec
    _codec = codec


def configured() -> Codec:
    """Return the process-wide codec; plaintext when never configured."""
    return _codec if _codec is not None else Codec.plaintext()


def reset() -> None:
    """Forget the process-wide codec (tests)."""
    global _codec
    _codec = None

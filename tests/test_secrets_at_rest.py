"""Credential-at-rest envelope codec (``env:1:<kid>:<token>``)."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from mcprouter.secrets_at_rest import (
    PREFIX,
    Codec,
    MalformedEnvelope,
    SecretsError,
    UndecryptableValue,
    UnknownSecretsKey,
    configure,
    configured,
    kid_for,
    reset,
)
from mcprouter.settings import Settings

KEY = Fernet.generate_key().decode()
OLD_KEY = Fernet.generate_key().decode()
KID = kid_for(KEY)
OLD_KID = kid_for(OLD_KEY)
SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def codec() -> Codec:
    return Codec({KID: KEY, OLD_KID: OLD_KEY}, KID)


def test_kid_is_eight_hex_chars_matching_the_sha256_rule():
    assert len(KID) == 8
    assert set(KID) <= set("0123456789abcdef")
    digest = hashlib.sha256(base64.urlsafe_b64decode(KEY)).hexdigest()
    assert KID == digest[:8]
    # Public id: never the key, never a prefix of it.
    assert KEY not in KID and not KEY.startswith(KID)


def test_kid_is_stable_across_processes():
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from mcprouter.secrets_at_rest import kid_for; "
            "print(kid_for(sys.argv[1]))",
            KEY,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == KID


@pytest.mark.parametrize("plaintext", ["", "sk-test-123", "p@ss:word", "unicode-é-✓"])
def test_roundtrip_per_value(codec: Codec, plaintext: str):
    envelope = codec.encrypt_value(plaintext)
    assert envelope.startswith(PREFIX)
    assert envelope.split(":", 3)[2] == KID
    assert codec.decrypt_value(envelope) == plaintext


def test_roundtrip_per_dict_preserves_keys_order_and_length(codec: Codec):
    creds = {"api_key": "abc", "token": "xyz", "password": "p@ss"}
    encrypted = codec.encrypt_env(creds)
    assert list(encrypted) == list(creds)
    assert len(encrypted) == len(creds)
    assert codec.decrypt_env(encrypted) == creds
    assert list(codec.decrypt_env(encrypted)) == list(creds)


def test_ciphertext_differs_but_decrypts_equal(codec: Codec):
    first = codec.encrypt_value("same-input")
    second = codec.encrypt_value("same-input")
    assert first != second
    assert codec.decrypt_value(first) == codec.decrypt_value(second) == "same-input"


def test_plaintext_values_and_non_strings_pass_through(codec: Codec):
    assert codec.decrypt_value("legacy-plaintext") == "legacy-plaintext"
    assert codec.decrypt_value("env:2:whatever") == "env:2:whatever"
    mixed: dict[str, Any] = {"text": "legacy", "number": 3, "nothing": None}
    assert codec.decrypt_env(mixed) == mixed


def test_unknown_kid_names_the_kid_but_not_the_token(codec: Codec):
    token = Fernet(KEY).encrypt(b"secret").decode()
    envelope = f"{PREFIX}deadbeef:{token}"
    with pytest.raises(UnknownSecretsKey) as excinfo:
        codec.decrypt_value(envelope)
    message = str(excinfo.value)
    assert "deadbeef" in message
    assert token not in message
    assert KEY not in message


def test_tampered_token_raises_undecryptable_without_echoing_it(codec: Codec):
    envelope = codec.encrypt_value("hello")
    kid, token = envelope.split(":", 3)[2:]
    tampered = token[:10] + ("A" if token[10] != "A" else "B") + token[11:]
    with pytest.raises(UndecryptableValue) as excinfo:
        codec.decrypt_value(f"{PREFIX}{kid}:{tampered}")
    message = str(excinfo.value)
    assert kid in message
    assert "could not be decrypted" in message
    assert tampered not in message


@pytest.mark.parametrize(
    "envelope",
    [PREFIX, f"{PREFIX}abcd", f"{PREFIX}nothex12:dGVzdA=="],
)
def test_malformed_envelope_raises(codec: Codec, envelope: str):
    with pytest.raises(MalformedEnvelope):
        codec.decrypt_value(envelope)


def test_needs_reencrypt_tracks_plaintext_and_key_rotation(codec: Codec):
    non_string_env: dict[str, Any] = {"k": 3}
    assert codec.needs_reencrypt({"k": "legacy-plaintext"}) is True
    assert codec.needs_reencrypt(non_string_env) is True
    assert codec.needs_reencrypt(codec.encrypt_env({"k": "v"})) is False

    old_codec = Codec({KID: KEY, OLD_KID: OLD_KEY}, OLD_KID)
    old_envelope = old_codec.encrypt_env({"k": "v"})
    assert codec.needs_reencrypt(old_envelope) is True
    assert codec.decrypt_env(old_envelope) == {"k": "v"}

    rotated = codec.encrypt_env(codec.decrypt_env(old_envelope))
    assert codec.needs_reencrypt(rotated) is False


def test_plaintext_codec_is_the_identity():
    plaintext = Codec.plaintext()
    assert plaintext.at_rest == "plaintext"
    assert plaintext.current_kid() == ""
    assert plaintext.encrypt_value("value") == "value"
    assert plaintext.decrypt_value("value") == "value"
    assert plaintext.encrypt_env({"k": "value"}) == {"k": "value"}
    assert plaintext.decrypt_env({"k": "value"}) == {"k": "value"}
    assert plaintext.needs_reencrypt({"k": "value"}) is True


def test_keyed_codec_reports_encrypted_at_rest(codec: Codec):
    assert codec.at_rest == "encrypted"
    assert codec.current_kid() == KID


def test_from_settings_uses_current_key_and_accepts_old_keys():
    settings = Settings(secrets_key=KEY, secrets_old_keys=(OLD_KEY,))
    codec = Codec.from_settings(settings)
    assert codec.at_rest == "encrypted"
    assert codec.current_kid() == KID
    assert codec.decrypt_env(Codec({OLD_KID: OLD_KEY}, OLD_KID).encrypt_env({"k": "v"})) == {
        "k": "v"
    }
    assert Codec.from_settings(Settings()).at_rest == "plaintext"


def test_colliding_kid_ring_is_rejected():
    class DuplicateKidRing(Mapping[str, str]):
        """A ring that yields the same kid for two distinct keys."""

        def __init__(self) -> None:
            self._values = [KEY, OLD_KEY]
            self._calls = 0

        def __getitem__(self, kid: str) -> str:
            if kid != KID:
                raise KeyError(kid)
            value = self._values[self._calls % len(self._values)]
            self._calls += 1
            return value

        def __iter__(self) -> Iterator[str]:
            return iter([KID, KID])

        def __len__(self) -> int:
            return 2

    with pytest.raises(SecretsError, match="two keys"):
        Codec(DuplicateKidRing(), KID)


def test_configured_defaults_to_plaintext_and_reset_restores_it():
    reset()
    assert configured().at_rest == "plaintext"
    codec = Codec({KID: KEY}, KID)
    configure(codec)
    assert configured() is codec
    reset()
    assert configured().at_rest == "plaintext"

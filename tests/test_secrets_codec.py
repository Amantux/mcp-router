"""The credential at-rest format (mcprouter.secrets): the wrapper shape, the
dual-read decode, the curated errors, and the key-material discipline (the key
is never printed, logged, or put in an exception message). No database."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet

from mcprouter.secrets import (
    SecretsDecryptError,
    SecretsKeyError,
    configure_key,
    current_key,
    decode_env,
    encode_env,
    fingerprint,
    is_encrypted,
)

PLAIN = "hunter2-super-secret-token"
ENV = {"GITHUB_TOKEN": PLAIN, "API_KEY": "another-secret-value"}


@pytest.fixture(autouse=True)
def _clean_key_slot() -> Iterator[None]:
    """The key slot is process state: never leak it between tests."""
    configure_key(None)
    yield
    configure_key(None)


def _key() -> bytes:
    return Fernet.generate_key()


# --- round trip ----------------------------------------------------------------


def test_round_trip_with_generated_key() -> None:
    key = _key()
    encoded = encode_env(ENV, key)
    assert decode_env(encoded, key) == ENV


def test_round_trip_accepts_str_and_bytes_key() -> None:
    key = _key()
    encoded = encode_env(ENV, key)
    assert decode_env(encoded, key.decode("ascii")) == ENV
    assert decode_env(encoded, key) == ENV


def test_encoded_shape_keys_unchanged_and_column_stays_str() -> None:
    encoded = encode_env(ENV, _key())
    assert set(encoded) == set(ENV)  # names pass through untouched
    for value in encoded.values():
        parsed = json.loads(value)
        assert set(parsed) == {"v", "ct"}
        assert parsed["v"] == 1 and isinstance(parsed["v"], int)
        assert isinstance(parsed["ct"], str)
        assert all(isinstance(v, str) for v in encoded.values())


def test_empty_env_round_trips() -> None:
    assert decode_env(encode_env({}, _key()), _key()) == {}


def test_encode_output_contains_no_plaintext_substring() -> None:
    encoded = encode_env(ENV, _key())
    blob = json.dumps(encoded)
    for needle in (PLAIN, "another-secret-value", "hunter2"):
        assert needle not in blob


def test_encode_without_key_refuses_naming_the_var() -> None:
    with pytest.raises(SecretsKeyError, match="MCPR_SECRETS_KEY"):
        encode_env(ENV, "")


# --- is_encrypted: the only encrypted-check ------------------------------------


def test_is_encrypted_plain_strings_are_false() -> None:
    for value in (
        "",
        PLAIN,
        "not json",
        '{"other": 1}',  # JSON dict lacking the marker
        '{"ct": "abc"}',  # ciphertext field but no version marker
        '{"v": "1", "ct": "abc"}',  # version must be an integer
        '{"v": 1}',  # marker but no ciphertext field
        "1",
        "null",
        "[1, 2]",
    ):
        assert is_encrypted(value) is False, value


def test_is_encrypted_wrapped_value_is_true() -> None:
    encoded = encode_env({"K": PLAIN}, _key())
    assert is_encrypted(encoded["K"]) is True


def test_is_encrypted_true_for_any_integer_version_and_string_ct() -> None:
    # Detection is shape-only: an unknown version still IS encrypted (it must
    # never be mistaken for plaintext); decode_env rejects it below.
    assert is_encrypted('{"v": 2, "ct": "abc"}') is True
    assert is_encrypted('{"v": -3, "ct": ""}') is True


# --- decode_env: dual-read and the curated errors -------------------------------


def test_decode_passes_plaintext_through_even_with_key() -> None:
    # Migration window: rows written before encryption still read.
    assert decode_env({"K": PLAIN}, _key()) == {"K": PLAIN}


def test_decode_passes_plaintext_through_without_key() -> None:
    # Keyless read-only mode: plaintext reads, no crash.
    assert decode_env({"K": PLAIN}, None) == {"K": PLAIN}
    assert decode_env({"K": PLAIN}, _key().decode()) == {"K": PLAIN}


def test_decode_mixed_row() -> None:
    key = _key()
    row = dict(ENV)
    row.update(encode_env({"EXTRA": "extra-secret"}, key))
    decoded = decode_env(row, key)
    assert decoded == {**ENV, "EXTRA": "extra-secret"}


def test_decode_wrong_key_raises_decrypt_error() -> None:
    encoded = encode_env(ENV, _key())
    with pytest.raises(SecretsDecryptError):
        decode_env(encoded, _key())


def test_decode_without_key_raises_key_error_naming_the_var() -> None:
    encoded = encode_env(ENV, _key())
    with pytest.raises(SecretsKeyError) as ei:
        decode_env(encoded, None)
    assert "MCPR_SECRETS_KEY" in str(ei.value)


def test_decode_unknown_version_raises_and_never_returns_ciphertext() -> None:
    key = _key()
    wrapped = encode_env({"K": PLAIN}, key)
    future = json.loads(wrapped["K"])
    future["v"] = 999
    with pytest.raises(SecretsDecryptError):
        decode_env({"K": json.dumps(future)}, key)


def test_decode_corrupt_wrapper_raises() -> None:
    key = _key()
    good = json.loads(encode_env({"K": PLAIN}, key)["K"])
    extra = dict(good, junk="x")  # not the exact wrapper shape
    tampered = dict(good, ct="!!!not-base64!!!")
    for value in (json.dumps(extra), json.dumps(tampered), '{"v": 1, "ct": "aGk"}'):
        with pytest.raises(SecretsDecryptError):
            decode_env({"K": value}, key)


def test_error_messages_carry_no_key_material() -> None:
    key = _key()
    encoded = encode_env(ENV, key)
    wrong = _key()
    with pytest.raises(SecretsDecryptError) as ei:
        decode_env(encoded, wrong)
    text = str(ei.value)
    assert key.decode("ascii") not in text
    assert PLAIN not in text
    with pytest.raises(SecretsKeyError) as ei_key:
        decode_env(encoded, None)
    assert key.decode("ascii") not in str(ei_key.value)


# --- fingerprint -----------------------------------------------------------------


def test_fingerprint_is_short_hex_and_stable() -> None:
    key = _key()
    fp = fingerprint(key)
    assert re.fullmatch(r"[0-9a-f]{12}", fp)
    assert fingerprint(key) == fp
    assert fingerprint(key.decode("ascii")) == fp  # str and bytes agree


def test_fingerprint_differs_per_key_and_never_equals_the_key() -> None:
    a, b = _key(), _key()
    assert fingerprint(a) != fingerprint(b)
    for key in (a, b):
        text = key.decode("ascii") if isinstance(key, bytes) else key
        assert fingerprint(key) != text
        assert text not in fingerprint(key)


# --- the process key slot ---------------------------------------------------------


def test_key_slot_unset_by_default_and_round_trips() -> None:
    assert current_key() is None  # never raises: keyless = plaintext read-only
    key = _key()
    configure_key(key)
    assert current_key() == key
    configure_key(None)
    assert current_key() is None


def test_slot_feeds_decode_without_key_error() -> None:
    key = _key()
    encoded = encode_env(ENV, key)
    configure_key(key)
    assert decode_env(encoded, current_key()) == ENV
    configure_key(None)
    with pytest.raises(SecretsKeyError):
        decode_env(encoded, current_key())

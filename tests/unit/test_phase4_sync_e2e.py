"""Phase 4 (4.6) — Client-side E2E sync encryption primitives & CLI keygen."""

from __future__ import annotations

import base64
import json

import pytest
from click.testing import CliRunner
from cryptography.exceptions import InvalidTag


def test_generate_key_format_and_uniqueness():
    from hippocampus.sync import crypto

    k1 = crypto.generate_key()
    k2 = crypto.generate_key()
    assert k1.startswith("b64:") and k2.startswith("b64:")
    assert k1 != k2
    raw = base64.urlsafe_b64decode(k1[4:])
    assert len(raw) == 32


def test_b64_key_roundtrip_and_tamper_detection():
    from hippocampus.sync import crypto

    key = crypto.generate_key()
    payload = {
        "id": "frag_01TEST",
        "content": "Secret token abc-123 & utf8: café",
        "tags": ["infra", "auth"],
        "pinned": True,
        "confidence": 0.75,
    }
    env = crypto.encrypt_payload(payload, key)
    assert env["_e2e"] == "aes256gcm-v1"
    assert env["kdf"] == "raw"
    assert env["salt"] == ""
    assert set(env) == {"_e2e", "kdf", "salt", "nonce", "ct"}
    # Plaintext must not appear in serialized envelope.
    serialized = json.dumps(env)
    assert "Secret token" not in serialized
    assert "café" not in serialized

    assert crypto.decrypt_payload(env, key) == payload

    # Wrong key fails authentication.
    wrong_key = crypto.generate_key()
    with pytest.raises(InvalidTag):
        crypto.decrypt_payload(env, wrong_key)

    # Tampered ciphertext fails authentication.
    ct_bytes = bytearray(base64.b64decode(env["ct"]))
    ct_bytes[0] ^= 0xFF
    tampered = {**env, "ct": base64.b64encode(bytes(ct_bytes)).decode("ascii")}
    with pytest.raises(InvalidTag):
        crypto.decrypt_payload(tampered, key)

    # Missing key fails loudly.
    with pytest.raises(ValueError, match="sync_e2e_key"):
        crypto.decrypt_payload(env, None)
    with pytest.raises(ValueError, match="sync_e2e_key"):
        crypto.decrypt_payload(env, "")


def test_passphrase_roundtrip_uses_random_salt_and_rejects_wrong_passphrase():
    from hippocampus.sync import crypto

    payload = {"id": "frag_pw", "content": "passphrase protected fact"}
    env1 = crypto.encrypt_payload(payload, "correct-horse-battery-staple")
    env2 = crypto.encrypt_payload(payload, "correct-horse-battery-staple")
    assert env1["kdf"] == "pbkdf2"
    assert len(base64.b64decode(env1["salt"])) == 16
    assert env1["salt"] != env2["salt"]
    assert env1["nonce"] != env2["nonce"]
    assert env1["ct"] != env2["ct"]

    assert crypto.decrypt_payload(env1, "correct-horse-battery-staple") == payload
    assert crypto.decrypt_payload(env2, "correct-horse-battery-staple") == payload

    with pytest.raises(InvalidTag):
        crypto.decrypt_payload(env1, "wrong-passphrase")

    # Key-type mismatch between b64: and passphrase fails cleanly.
    with pytest.raises(ValueError, match="passphrase"):
        crypto.decrypt_payload(env1, crypto.generate_key())


def test_plaintext_passthrough_and_validation_errors():
    from hippocampus.sync import crypto

    plain = {"id": "frag_plain", "content": "unencrypted op"}
    assert crypto.decrypt_payload(plain, None) is plain
    assert crypto.decrypt_payload(plain, crypto.generate_key()) is plain

    with pytest.raises(ValueError):
        crypto.encrypt_payload(plain, "b64:not-valid-base64!")
    with pytest.raises(ValueError):
        crypto.encrypt_payload(plain, "b64:" + base64.urlsafe_b64encode(b"short").decode("ascii"))
    with pytest.raises(ValueError):
        crypto.decrypt_payload({"_e2e": "aes999-v9"}, crypto.generate_key())


def test_cli_sync_keygen(hippo_env):
    from hippocampus.cli.main import cli
    from hippocampus.sync import crypto

    res = CliRunner().invoke(cli, ["sync", "keygen"])
    assert res.exit_code == 0, res.output
    key = res.output.strip()
    assert key.startswith("b64:")
    assert len(base64.urlsafe_b64decode(key[4:])) == 32
    # Confirm generated key works end-to-end.
    assert crypto.decrypt_payload(crypto.encrypt_payload({"ok": True}, key), key) == {"ok": True}

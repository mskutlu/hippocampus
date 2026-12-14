"""Optional client-side end-to-end encryption for sync op payloads."""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any

_SCHEME = "aes256gcm-v1"
_AAD = b"hippocampus-e2e-v1"
_PBKDF2_ITERATIONS = 200_000
_SALT_BYTES = 16
_NONCE_BYTES = 12
_KEY_BYTES = 32


def generate_key() -> str:
    """Return a random 256-bit E2E sync key prefixed with ``b64:``."""
    return "b64:" + base64.urlsafe_b64encode(os.urandom(_KEY_BYTES)).decode("ascii")


def _derive_key(key_str: str, salt: bytes | None) -> tuple[bytes, str, bytes]:
    """Derive a 32-byte AES key from a ``b64:`` key or passphrase."""
    if not key_str:
        raise ValueError("sync_e2e_key must not be empty")
    if key_str.startswith("b64:"):
        raw_b64 = key_str[4:].strip()
        try:
            raw_key = base64.b64decode(raw_b64, altchars=b"-_", validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("invalid b64: sync_e2e_key") from exc
        if len(raw_key) != _KEY_BYTES:
            raise ValueError(f"b64: sync_e2e_key must decode to {_KEY_BYTES} bytes, got {len(raw_key)}")
        return raw_key, "raw", b""

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    used_salt = os.urandom(_SALT_BYTES) if salt is None else salt
    if len(used_salt) == 0:
        raise ValueError("PBKDF2 salt must not be empty")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=used_salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    derived = kdf.derive(key_str.encode("utf-8"))
    return derived, "pbkdf2", used_salt


def encrypt_payload(payload: dict[str, Any], key_str: str) -> dict[str, Any]:
    """Encrypt an op payload dict using AES-256-GCM with AAD."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key, kdf_name, salt = _derive_key(key_str, None)
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, plaintext, _AAD)
    return {
        "_e2e": _SCHEME,
        "kdf": kdf_name,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def decrypt_payload(payload: dict[str, Any], key_str: str | None) -> dict[str, Any]:
    """Decrypt an op payload envelope if ``_e2e`` is present, else return unchanged."""
    if "_e2e" not in payload:
        return payload
    if payload.get("_e2e") != _SCHEME:
        raise ValueError(f"unsupported encrypted sync scheme: {payload.get('_e2e')!r}")
    if not key_str:
        raise ValueError("encrypted sync payload received but sync_e2e_key is not configured")

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        salt = base64.b64decode(str(payload.get("salt") or ""), validate=True)
        nonce = base64.b64decode(str(payload.get("nonce") or ""), validate=True)
        ct = base64.b64decode(str(payload.get("ct") or ""), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("malformed base64 in encrypted sync payload") from exc

    if len(nonce) != _NONCE_BYTES:
        raise ValueError(f"invalid nonce length: expected {_NONCE_BYTES}, got {len(nonce)}")

    kdf_in_payload = payload.get("kdf")
    if kdf_in_payload == "raw":
        if not key_str.startswith("b64:"):
            raise ValueError("encrypted sync payload uses raw key, but sync_e2e_key is a passphrase")
        key, _, _ = _derive_key(key_str, None)
    elif kdf_in_payload == "pbkdf2":
        if key_str.startswith("b64:"):
            raise ValueError("encrypted sync payload uses pbkdf2 passphrase, but sync_e2e_key is b64:")
        key, _, _ = _derive_key(key_str, salt)
    else:
        raise ValueError(f"unsupported encrypted sync kdf: {kdf_in_payload!r}")

    plaintext = AESGCM(key).decrypt(nonce, ct, _AAD)
    try:
        decoded = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("decrypted sync payload is not valid UTF-8 JSON") from exc
    if not isinstance(decoded, dict):
        raise ValueError("decrypted sync payload must be a JSON object")
    return decoded

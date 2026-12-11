"""Feishu event-subscription crypto helpers.

Feishu (Lark) can either send the event body in clear text (only the
verification token protects it) or encrypted with an Encrypt Key:

* envelope:  ``{"encrypt": "<base64>"}``
* cipher:    AES-256-CBC, key = sha256(encrypt_key), iv = first 16 bytes
             of the base64 payload, rest is PKCS#7 padded JSON.
* signature: ``sha256(timestamp + nonce + encrypt_key + raw_body)``

``cryptography`` is only needed when an Encrypt Key is configured, so the
service still runs dependency-free in clear-text mode.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any


class CryptoError(RuntimeError):
    """Raised when a payload cannot be decrypted/verified."""


def compute_signature(timestamp: str, nonce: str, encrypt_key: str, raw_body: bytes) -> str:
    """Feishu request signature over the *raw* body bytes."""
    mac = hashlib.sha256()
    mac.update((timestamp + nonce + encrypt_key).encode("utf-8"))
    mac.update(raw_body)
    return mac.hexdigest()


def verify_signature(
    timestamp: str,
    nonce: str,
    signature: str,
    encrypt_key: str,
    raw_body: bytes,
    max_skew_seconds: int = 0,
    now: int | None = None,
) -> bool:
    if not (timestamp and nonce and signature and encrypt_key):
        return False
    if max_skew_seconds > 0:
        import time

        current = int(time.time()) if now is None else now
        try:
            if abs(current - int(timestamp)) > max_skew_seconds:
                return False
        except ValueError:
            return False
    expected = compute_signature(timestamp, nonce, encrypt_key, raw_body)
    return hmac.compare_digest(expected, signature)


def decrypt_payload(encrypted: str, encrypt_key: str) -> dict[str, Any]:
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise CryptoError(
            "FEISHU_ENCRYPT_KEY is set but the 'cryptography' package is missing; "
            "install requirements.txt or clear the key to use clear-text events"
        ) from exc

    try:
        raw = base64.b64decode(encrypted)
    except Exception as exc:
        raise CryptoError("encrypt payload is not valid base64") from exc
    if len(raw) < 32 or len(raw) % 16 != 0:
        raise CryptoError("encrypt payload has an invalid block size")

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv, ciphertext = raw[:16], raw[16:]
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
    except Exception as exc:
        raise CryptoError("cannot decrypt payload: wrong Encrypt Key or corrupted body") from exc

    try:
        payload = json.loads(plain.decode("utf-8"))
    except Exception as exc:
        raise CryptoError("decrypted payload is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CryptoError("decrypted payload is not a JSON object")
    return payload


def encrypt_payload(payload: dict[str, Any], encrypt_key: str) -> str:
    """Inverse of :func:`decrypt_payload`; used by tests and local fixtures."""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv = b"0123456789abcdef"
    padder = padding.PKCS7(128).padder()
    plain = padder.update(json.dumps(payload).encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(plain) + encryptor.finalize()
    return base64.b64encode(iv + ciphertext).decode("ascii")

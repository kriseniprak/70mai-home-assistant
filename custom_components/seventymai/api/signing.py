"""Request signing and payload crypto of the 70mai cloud.

Recovered from the 70mai Android app v4.6.0:

* every request body carries ``uuid``, ``channel``, ``ts`` (ms) and ``token``
  and is signed with ``sig = md5(token + uuid + channel + ts + SECRET)``
  (``com.banyac.midrive.app.retrofit.p1.C0`` + native ``libbanyackey.so``);
* the login hashes the password as ``md5("dashcam" + password + SECRET)`` and
  signs ``deviceType + email + "null" + passWord + ts + SECRET``;
* the cloud WebSocket encrypts every frame after authentication with
  AES/ECB/PKCS5 using the base64 ``websocketAesKey`` (``k1.a``).
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import PASSWORD_PREFIX


def md5_hex(data: str) -> str:
    """Return the lowercase hex md5 of a UTF-8 string."""
    return hashlib.md5(data.encode("utf-8")).hexdigest()


def sign_request(token: str | None, uuid: str, channel: int, ts: int, secret: str) -> str:
    """Signature of a generic authenticated request."""
    return md5_hex(f"{token or ''}{uuid}{channel}{ts}{secret}")


def hash_password(password: str, secret: str) -> str:
    """``passWord`` field of the login request."""
    return md5_hex(f"{PASSWORD_PREFIX}{password}{secret}")


def sign_login(device_type: int, email: str, password_hash: str, ts: int, secret: str) -> str:
    """Signature of the login request (note the literal ``"null"``)."""
    return md5_hex(f"{device_type}{email}null{password_hash}{ts}{secret}")


# --------------------------------------------------------------------------- #
# WebSocket AES/ECB/PKCS5 helpers
# --------------------------------------------------------------------------- #


def _b64decode_any(value: str) -> bytes:
    """Decode standard or URL-safe base64, tolerating missing padding."""
    value = value.strip().replace("\n", "").replace("\r", "")
    value = value.replace("-", "+").replace("_", "/")
    value += "=" * (-len(value) % 4)
    return base64.b64decode(value)


def ws_encrypt(plaintext: str, key_b64: str) -> str:
    """Encrypt a WebSocket frame like the app (URL-safe base64, no wrapping)."""
    key = _b64decode_any(key_b64)
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    raw = encryptor.update(data) + encryptor.finalize()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def ws_decrypt(ciphertext: str, key_b64: str) -> str:
    """Decrypt a WebSocket frame sent by the server."""
    key = _b64decode_any(key_b64)
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    data = decryptor.update(_b64decode_any(ciphertext)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(data) + unpadder.finalize()).decode("utf-8")

"""Signature and websocket crypto helpers."""

from __future__ import annotations

import base64
import json

from custom_components.seventymai.api.const import SIGN_SECRETS
from custom_components.seventymai.api.signing import (
    hash_password,
    sign_login,
    sign_request,
    ws_decrypt,
    ws_encrypt,
)

SECRET = SIGN_SECRETS[0]
TOKEN = "test-token"
UUID = "TEST-UUID-0000"
CHANNEL = 3001013
TS = 1700000000000

# Independent vectors from the 70maiclient test suite (same formulas, other code).
SIG_WITH_TOKEN = "713a28073109fbe325241623d0bfda61"
SIG_WITHOUT_TOKEN = "3e6db526dd12ea2e1cdb8fbcaacfb62b"
PASSWORD_HASH = "2b7ccc470184853ef69ccf33bac1e693"
LOGIN_SIG = "96cdcc6142aac24bf4721e32aaa71736"


def test_sign_request() -> None:
    assert sign_request(TOKEN, UUID, CHANNEL, TS, SECRET) == SIG_WITH_TOKEN
    assert sign_request(None, UUID, CHANNEL, TS, SECRET) == SIG_WITHOUT_TOKEN


def test_login_hashes() -> None:
    password_hash = hash_password("hunter2", SECRET)
    assert password_hash == PASSWORD_HASH
    assert sign_login(3, "test@example.com", password_hash, TS, SECRET) == LOGIN_SIG


def test_ws_roundtrip_and_formats() -> None:
    key = base64.b64encode(bytes(range(16))).decode()
    message = json.dumps({"type": 200005, "deviceId": "abc", "obj": {"operateId": "WsRequest-1"}})
    encrypted = ws_encrypt(message, key)
    assert "+" not in encrypted and "/" not in encrypted  # URL-safe like the app
    assert ws_decrypt(encrypted, key) == message
    # The server answers with standard base64, possibly wrapped.
    standard = base64.b64encode(base64.urlsafe_b64decode(encrypted)).decode()
    wrapped = "\n".join(standard[i : i + 76] for i in range(0, len(standard), 76))
    assert ws_decrypt(wrapped, key) == message

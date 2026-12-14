"""HTTP handshake with the dashcam through the P2P tunnel (port 80).

Before the AV stream the 70mai app (``com.banyac.dashcam.ui.activity.cellularnet.u``)
talks to the dashcam CGI API mapped on a local port:

1. ``SecretKeyConfirm.cgi?&-secretbody=<b64>``: ``secretbody`` is
   ``user=<userID>,source=4G,aeskey=<32 hex>,ts=<ms>`` encrypted with the
   dashcam RSA public key (``wifiPublicKey`` of the cloud device record,
   PKCS#1 v1.5 in 117-byte blocks). The answer carries a ``token`` encrypted
   with that AES key (AES-128-CBC, IV 00..0F): the *connect key*.
2. ``getstreamlicensed.cgi`` signed with the connect key
   (``&-signkey=md5(<cgi>?<raw params>&-source=4G&-timestamp=<s> + key)``)
   tells whether the dashcam will stream (``getstream``/``remote_live_enable``).

Every answer is ``{"ResultCode": "0", "Result": ...}``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from typing import Any
from urllib.parse import quote
from urllib.request import urlopen

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

SOURCE = "4G"
HTTP_TIMEOUT = 12
_IV = bytes(range(16))


class HandshakeError(Exception):
    """The dashcam refused or did not answer the handshake."""


def rsa_encrypt(plain: bytes, public_key_b64: str) -> str:
    """Encrypt like the app: PKCS#1 v1.5 in 117-byte blocks, base64 without newlines."""
    try:
        key = serialization.load_der_public_key(base64.b64decode(public_key_b64))
    except ValueError as err:
        raise HandshakeError(f"invalid dashcam public key ({err})") from err
    chunks = [key.encrypt(plain[i : i + 117], asym_padding.PKCS1v15()) for i in range(0, len(plain), 117)]
    return base64.b64encode(b"".join(chunks)).decode()


def aes_decrypt(data: bytes, key_hex: str) -> bytes:
    decryptor = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(_IV)).decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _param(name: str, value: str, *, encode: bool) -> str:
    return f"&-{name}=" + (quote(value, safe="*-._") if encode else value)


def _get_ci(data: Any, key: str) -> Any:
    """Case-insensitive lookup, like the fastjson mapping of the app."""
    if not isinstance(data, dict):
        return None
    return next((value for name, value in data.items() if str(name).lower() == key.lower()), None)


def _result(url: str, what: str) -> Any:
    try:
        with urlopen(url, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
    except OSError as err:
        raise HandshakeError(f"{what}: {err}") from err
    try:
        answer = json.loads(body)
    except ValueError as err:
        raise HandshakeError(f"{what}: unexpected answer {body[:120]!r}") from err
    if str(answer.get("ResultCode")) != "0":
        raise HandshakeError(f"{what}: ResultCode {answer.get('ResultCode')}")
    result = answer.get("Result")
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return result
    return result


def confirm_secret_key(base_url: str, user_id: int | str, public_key_b64: str) -> str:
    """Return the connect key negotiated with the dashcam."""
    aes_key = os.urandom(16).hex().upper()
    body = f"user={user_id},source={SOURCE},aeskey={aes_key},ts={int(time.time() * 1000)}"
    secret = rsa_encrypt(body.encode(), public_key_b64)
    url = f"{base_url}/cgi-bin/SecretKeyConfirm.cgi?" + _param("secretbody", secret, encode=True)
    result = _result(url, "SecretKeyConfirm")
    # The app maps the answer with fastjson, which ignores the case ("Token").
    token = _get_ci(result, "token")
    if not token:
        shape = sorted(result) if isinstance(result, dict) else type(result).__name__
        raise HandshakeError(f"SecretKeyConfirm: no token in the answer ({shape})")
    try:
        return aes_decrypt(base64.b64decode(token), aes_key).decode()
    except ValueError as err:
        raise HandshakeError(f"SecretKeyConfirm: cannot decrypt the token ({err})") from err


def signed_url(base_url: str, cgi: str, connect_key: str, params: dict[str, str] | None = None) -> str:
    """Build a request URL signed like ``buildSignedRequestUrl`` of the app."""
    params = {**(params or {}), "source": SOURCE, "timestamp": str(int(time.time()))}
    raw = cgi + "?" + "".join(_param(k, v, encode=False) for k, v in params.items())
    encoded = cgi + "?" + "".join(_param(k, v, encode=True) for k, v in params.items())
    sign = hashlib.md5((raw + connect_key).encode()).hexdigest()
    return f"{base_url}/cgi-bin/{encoded}" + _param("signkey", sign, encode=False)


def get_stream_licensed(base_url: str, connect_key: str) -> dict[str, Any]:
    result = _result(signed_url(base_url, "getstreamlicensed.cgi", connect_key), "getstreamlicensed")
    if not isinstance(result, dict):
        raise HandshakeError(f"getstreamlicensed: unexpected result {result!r}")
    # Same mapping as the app: names ignore the case, values compared as text.
    return {str(k).lower(): None if v is None else str(v) for k, v in result.items()}


def get_dvr_state(base_url: str, connect_key: str) -> dict[str, str | None]:
    """State of the dashcam (getdvrstate.cgi): connected cameras, recording, parking."""
    result = _result(signed_url(base_url, "getdvrstate.cgi", connect_key), "getdvrstate")
    if not isinstance(result, dict):
        raise HandshakeError(f"getdvrstate: unexpected result {result!r}")
    return {str(k).lower(): None if v is None else str(v) for k, v in result.items()}


def camera_unavailable(state: dict[str, str | None], camera: str) -> str | None:
    """Return why the dashcam cannot show ``camera``, or None.

    Same rules as the app, which offers the switch only when the rear camera
    is connected (``backcam``) or the cabin recording is on
    (``internal_record_enable``).
    """
    if camera == "rear" and state.get("backcam") not in (None, "1"):
        return "the rear camera is not connected to the dashcam (backcam=0)"
    if camera == "cabin" and state.get("internal_record_enable") not in (None, "1"):
        return "the cabin recording is turned off on the dashcam (turn it on in the 70mai app)"
    return None


def check_license(lic: dict[str, Any]) -> str | None:
    """Return why the dashcam will not stream, or None (rules of the app)."""
    if lic.get("remote_live_enable") is not None:
        if lic.get("device_state") == "1" and lic.get("remote_live_enable") != "1":
            return "remote live view disabled on the dashcam"
        if lic.get("getstream") != "1":
            return "the dashcam has no stream available"
        return None
    if lic.get("getstream") == "1":
        return None
    return "the dashcam refused the stream license"


def authorize_stream(base_url: str, user_id: int | str, public_key_b64: str) -> tuple[str, dict[str, Any]]:
    """Run the whole handshake; return (connect key, license).

    Raise HandshakeError when the stream is refused.
    """
    key = confirm_secret_key(base_url, user_id, public_key_b64)
    _LOGGER.debug("Connect key negotiated (%d chars)", len(key))
    lic = get_stream_licensed(base_url, key)
    _LOGGER.debug("Stream license: %s", lic)
    if reason := check_license(lic):
        raise HandshakeError(reason)
    return key, lic


def select_sensor(base_url: str, connect_key: str, sensor: str, *, timeout: float = HTTP_TIMEOUT) -> None:
    """Choose the camera shown by the RTSP live stream (livestream/12).

    Sensors as in the app: "0" front, "1" rear, "2" cabin. The app ignores the
    answer; a JSON answer with a ResultCode other than 0 is reported here.
    """
    url = signed_url(base_url, "setwifistream.cgi", connect_key, {"sensor": sensor})
    try:
        with urlopen(url, timeout=timeout) as resp:
            body = resp.read(1024).decode("utf-8", "replace")
    except OSError as err:
        raise HandshakeError(f"setwifistream: {err}") from err
    _LOGGER.debug("setwifistream sensor=%s answered %r", sensor, body[:120])
    try:
        answer = json.loads(body)
    except ValueError:
        return
    if isinstance(answer, dict) and "ResultCode" in answer and str(answer["ResultCode"]) != "0":
        raise HandshakeError(f"setwifistream: ResultCode {answer['ResultCode']}")

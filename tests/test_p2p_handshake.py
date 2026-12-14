"""Stream-license handshake against a fake dashcam CGI server."""

from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
from urllib.parse import unquote

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest

from custom_components.seventymai.p2p import handshake

CONNECT_KEY = "k3yFromTheDashcam"


def _params(query: str) -> dict[str, str]:
    """Parse the ``&-name=value`` query of the dashcam CGI API."""
    out = {}
    for part in query.split("&-")[1:]:
        name, _, value = part.partition("=")
        out[name] = value
    return out


def _signed_ok(cgi: str, params: dict[str, str]) -> bool:
    raw = cgi + "?" + "".join(f"&-{k}={unquote(v)}" for k, v in params.items() if k != "signkey")
    return hashlib.md5((raw + CONNECT_KEY).encode()).hexdigest() == params.get("signkey")


class FakeDashcam:
    def __init__(self, license_result: dict | None = None) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        der = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        self.public_key = base64.b64encode(der).decode()
        self.license = license_result or {"getstream": "1", "remote_live_enable": "1", "device_state": "1"}
        self.secret_body: str | None = None
        self.signed: dict[str, str] | None = None
        self.sensors: list[str] = []
        self.sensor_answer = b"Success"
        self.dvr_state: dict = {"backcam": "1", "internal_record_enable": "0", "sensor": "0"}
        dashcam = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                path, _, query = self.path.partition("?")
                params = _params(query)
                if path == "/cgi-bin/SecretKeyConfirm.cgi":
                    result = dashcam.confirm(unquote(params["secretbody"]))
                elif path == "/cgi-bin/getstreamlicensed.cgi":
                    dashcam.signed = params
                    raw = "getstreamlicensed.cgi?" + "".join(
                        f"&-{k}={unquote(v)}" for k, v in params.items() if k != "signkey"
                    )
                    ok = hashlib.md5((raw + CONNECT_KEY).encode()).hexdigest() == params["signkey"]
                    result = json.dumps(dashcam.license) if ok else None
                elif path == "/cgi-bin/getdvrstate.cgi":
                    result = json.dumps(dashcam.dvr_state) if _signed_ok("getdvrstate.cgi", params) else None
                elif path == "/cgi-bin/setwifistream.cgi":
                    assert _signed_ok("setwifistream.cgi", params), params
                    dashcam.sensors.append(params["sensor"])
                    self._send(dashcam.sensor_answer)
                    return
                else:
                    result = None
                answer = {"ResultCode": "0", "Result": result} if result else {"ResultCode": "-6677"}
                self._send(json.dumps(answer).encode())

            def _send(self, data: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def confirm(self, secret: str) -> str:
        blob = base64.b64decode(secret)
        size = self.key.key_size // 8
        plain = b"".join(
            self.key.decrypt(blob[i : i + size], asym_padding.PKCS1v15()) for i in range(0, len(blob), size)
        ).decode()
        self.secret_body = plain
        fields = dict(item.split("=", 1) for item in plain.split(","))
        padder = padding.PKCS7(128).padder()
        data = padder.update(CONNECT_KEY.encode()) + padder.finalize()
        enc = Cipher(algorithms.AES(bytes.fromhex(fields["aeskey"])), modes.CBC(bytes(range(16)))).encryptor()
        token = base64.b64encode(enc.update(data) + enc.finalize()).decode()
        return json.dumps({"Token": token})

    def __enter__(self) -> FakeDashcam:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_handshake_negotiates_key_and_license() -> None:
    with FakeDashcam() as cam:
        key, lic = handshake.authorize_stream(cam.url, 4242, cam.public_key)
    assert key == CONNECT_KEY
    assert lic["getstream"] == "1"
    fields = dict(item.split("=", 1) for item in cam.secret_body.split(","))
    assert fields["user"] == "4242"
    assert fields["source"] == "4G"
    assert len(fields["aeskey"]) == 32
    assert cam.signed["source"] == "4G"
    assert cam.signed["timestamp"].isdigit()


@pytest.mark.parametrize(
    ("lic", "reason"),
    [
        ({"getstream": "1", "remote_live_enable": "0", "device_state": "1"}, "remote live view disabled"),
        ({"getstream": "0", "remote_live_enable": "1", "device_state": "0"}, "no stream"),
        ({"getstream": "0"}, "refused"),
        ({"GetStream": 0, "Remote_Live_Enable": 1}, "no stream"),
    ],
)
def test_handshake_refused(lic: dict, reason: str) -> None:
    with FakeDashcam(lic) as cam, pytest.raises(handshake.HandshakeError, match=reason):
        handshake.authorize_stream(cam.url, 1, cam.public_key)


def test_check_license_accepts_legacy_answer() -> None:
    assert handshake.check_license({"getstream": "1"}) is None


def test_invalid_public_key() -> None:
    with pytest.raises(handshake.HandshakeError, match="invalid dashcam public key"):
        handshake.confirm_secret_key("http://127.0.0.1:9", 1, "AAAA")


def test_unreachable_dashcam() -> None:
    with FakeDashcam() as cam:
        key = cam.public_key
    with pytest.raises(handshake.HandshakeError, match="SecretKeyConfirm"):
        handshake.confirm_secret_key("http://127.0.0.1:9", 1, key)


@pytest.mark.parametrize("answer", [b"Success", b'{"ResultCode": "0"}', b""])
def test_select_sensor(answer: bytes) -> None:
    with FakeDashcam() as cam:
        cam.sensor_answer = answer
        handshake.select_sensor(cam.url, CONNECT_KEY, "1")
    assert cam.sensors == ["1"]


def test_dvr_state() -> None:
    with FakeDashcam() as cam:
        cam.dvr_state = {"backcam": 1, "internal_record_enable": "0", "Sensor": "0"}
        state = handshake.get_dvr_state(cam.url, CONNECT_KEY)
    assert state == {"backcam": "1", "internal_record_enable": "0", "sensor": "0"}
    assert handshake.camera_unavailable(state, "rear") is None
    assert "cabin recording" in handshake.camera_unavailable(state, "cabin")
    assert handshake.camera_unavailable(state, "front") is None


def test_dvr_state_rear_missing() -> None:
    state = {"backcam": "0", "internal_record_enable": "1"}
    assert "rear camera is not connected" in handshake.camera_unavailable(state, "rear")
    assert handshake.camera_unavailable(state, "cabin") is None
    # Older firmware without the fields: let the stream decide.
    assert handshake.camera_unavailable({}, "rear") is None


def test_select_sensor_refused() -> None:
    with FakeDashcam() as cam:
        cam.sensor_answer = b'{"ResultCode": "-1"}'
        with pytest.raises(handshake.HandshakeError, match="ResultCode -1"):
            handshake.select_sensor(cam.url, CONNECT_KEY, "2")

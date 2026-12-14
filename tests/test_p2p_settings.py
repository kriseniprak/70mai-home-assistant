"""Dashcam settings against a fake CGI server."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import unquote

import pytest

from custom_components.seventymai.p2p import settings, settings_once
from custom_components.seventymai.p2p.dashcam import DashcamConnection
from custom_components.seventymai.p2p.iotc import DashcamError

KEY = "connect-key"


class Dashcam:
    """getAllMenu / set*.cgi of a dashcam, checking the signature."""

    def __init__(self) -> None:
        self.menu = {
            "Collision_detection_enable": "1",
            "collision_detection_sens": "4",
            "default_duration": "0",
            "parking_duration": ["0", "24"],
            "parking_record_mode": "0",
            "internal_record_enable": "0",
            "key_volume": 1,
            "bleWifiPwd": "hidden",
        }
        self.backcam = "0"
        self.wire = "0"
        self.refused: set[str] = set()
        self.writes: list[tuple[str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                cgi, _, query = self.path.removeprefix("/cgi-bin/").partition("?")
                params = dict(part.split("=", 1) for part in query.split("&-") if part)
                sign = params.pop("signkey")
                raw = cgi + "?" + "".join(f"&-{k}={unquote(v)}" for k, v in params.items())
                assert sign == hashlib.md5((raw + KEY).encode()).hexdigest()
                body = json.dumps(outer.answer(cgi, params)).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def answer(self, cgi: str, params: dict[str, str]) -> dict:
        if cgi == "getAllMenu.cgi":
            return {"ResultCode": "0", "Result": self.menu}
        if cgi == "getparkingwire.cgi":
            return {"ResultCode": "0", "Result": {"parkingwire": self.wire}}
        if cgi == "getdvrstate.cgi":
            return {"ResultCode": "0", "Result": {"backcam": self.backcam}}
        if cgi in self.refused:
            return {"ResultCode": "-1"}
        values = {k: v for k, v in params.items() if k not in ("source", "timestamp")}
        self.writes.append((cgi, values))
        name = next(n for n, s in settings.SETTINGS.items() if s.cgi == cgi and s.param in values)
        key = next(k for k in self.menu if k.lower() == name)
        self.menu[key] = values[settings.SETTINGS[name].param]
        return {"ResultCode": "0", "Result": ""}


@pytest.fixture
def dashcam():
    cam = Dashcam()
    yield cam
    cam.http.shutdown()
    cam.http.server_close()


def test_read_hides_private_entries(dashcam: Dashcam) -> None:
    menu = settings.read_menu(dashcam.url, KEY)
    assert menu["collision_detection_enable"] == "1"
    assert menu["key_volume"] == "1"
    assert menu["parking_duration"] == ["0", "24"]
    assert not any("pwd" in name for name in menu)


def test_write_only_what_changes(dashcam: Dashcam) -> None:
    menu, errors = settings.apply_changes(
        dashcam.url, KEY, {"collision_detection_sens": "2", "key_volume": "1", "default_duration": "24"}
    )
    assert errors == {}
    assert dashcam.writes == [
        ("setparkingsens.cgi", {"collision_detection_sens": "2"}),
        ("setparkingduration.cgi", {"duration": "24"}),
    ]
    assert (menu["collision_detection_sens"], menu["default_duration"]) == ("2", "24")


def test_bad_changes_do_not_stop_the_others(dashcam: Dashcam) -> None:
    dashcam.refused = {"setparkingduration.cgi"}
    menu, errors = settings.apply_changes(
        dashcam.url,
        KEY,
        {
            "remote_live_enable": "0",  # not offered
            "volume_level": "1",  # not on this dashcam
            "collision_detection_sens": "9",
            "default_duration": "24",
            "key_volume": "0",
        },
    )
    assert set(errors) == {"remote_live_enable", "volume_level", "collision_detection_sens", "default_duration"}
    assert dashcam.writes == [("setkeyvolume.cgi", {"enable": "0"})]
    assert menu["key_volume"] == "0"


def test_parking_switch_needs_the_cable(dashcam: Dashcam) -> None:
    dashcam.wire = "1"
    _, errors = settings.apply_changes(dashcam.url, KEY, {"collision_detection_enable": "0"})
    assert "cable" in errors["collision_detection_enable"]
    assert dashcam.writes == []


@pytest.mark.parametrize(
    ("mode", "cabin", "backcam", "error"),
    [("1", "0", "1", "cabin"), ("2", "0", "0", "rear"), ("3", "1", "1", None)],
)
def test_record_mode_needs_its_cameras(dashcam: Dashcam, mode, cabin, backcam, error) -> None:
    dashcam.menu["internal_record_enable"] = cabin
    dashcam.backcam = backcam
    _, errors = settings.apply_changes(dashcam.url, KEY, {"parking_record_mode": mode})
    if error:
        assert error in errors["parking_record_mode"]
    else:
        assert errors == {}


class FakeConnection(DashcamConnection):
    """A connection whose tunnel leads to the fake dashcam."""

    url = ""
    log: list[str] = []
    fail = False

    def connect(self, *args, **kwargs) -> None:
        self.log.append("connect")
        if self.fail:
            raise DashcamError("the dashcam is not connected to the TUTK servers", offline=True)

    def open_cgi(self) -> None:
        self._cgi_base, self._connect_key = self.url, KEY

    def close(self) -> None:
        self.log.append("close")


def test_settings_once(dashcam: Dashcam, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeConnection, "url", dashcam.url)
    monkeypatch.setattr(FakeConnection, "log", [])
    values, errors = settings_once(FakeConnection("UID", "t", "eu"), {"key_volume": "0"})
    assert values["key_volume"] == "0" and errors == {}
    assert FakeConnection.log == ["connect", "close"]

    monkeypatch.setattr(FakeConnection, "fail", True)
    with pytest.raises(DashcamError, match="not connected"):
        settings_once(FakeConnection("UID", "t", "eu"), {})
    assert FakeConnection.log[-1] == "close"

"""What the connection decides: attempts, cameras, RTSP or AV channels."""

from __future__ import annotations

import threading

import pytest

from custom_components.seventymai.p2p import dashcam, handshake, rtsp
from custom_components.seventymai.p2p.dashcam import DashcamConnection
from custom_components.seventymai.p2p.iotc import DashcamError


def _connection() -> DashcamConnection:
    return DashcamConnection("TESTUID0000000000001", "token", "eu")


TIMEOUT = DashcamError("the dashcam does not answer")
REFUSED = DashcamError("the dashcam refused the tunnel token", fatal=True)


def _failing_connection(monkeypatch, outcomes: list[DashcamError | None]):
    """A DashcamConnection whose single attempts end with the given errors."""
    conn = _connection()
    calls: list[str] = []

    def attempt(timeout: float) -> None:
        calls.append("attempt")
        if error := outcomes.pop(0):
            raise error

    monkeypatch.setattr(conn, "_connect_once", attempt)
    monkeypatch.setattr(conn, "close", lambda: calls.append("close"))
    monkeypatch.setattr(dashcam, "RETRY_DELAY", 0)
    monkeypatch.setattr(dashcam, "RETRY_DELAY_OFFLINE", 0)
    return conn, calls


def test_connect_retries_like_the_app(monkeypatch) -> None:
    conn, calls = _failing_connection(monkeypatch, [TIMEOUT, TIMEOUT, None])
    conn.connect()
    assert calls == ["attempt", "close", "attempt", "close", "attempt"]


def test_connect_gives_up(monkeypatch) -> None:
    conn, calls = _failing_connection(monkeypatch, [TIMEOUT, TIMEOUT, TIMEOUT])
    with pytest.raises(DashcamError, match="does not answer"):
        conn.connect()
    assert calls.count("attempt") == 3


def test_connect_fatal_error_is_not_retried(monkeypatch) -> None:
    conn, calls = _failing_connection(monkeypatch, [REFUSED])
    with pytest.raises(DashcamError, match="refused the tunnel token"):
        conn.connect()
    assert calls == ["attempt", "close"]


def test_connect_stops_when_asked(monkeypatch) -> None:
    conn, calls = _failing_connection(monkeypatch, [TIMEOUT, None])
    stop = threading.Event()
    stop.set()
    with pytest.raises(DashcamError):
        conn.connect(stop=stop)
    assert calls == ["attempt", "close"]


_KEY = rtsp.AccessUnit(b"\x00\x00\x00\x01\x65", True, 1)
_DELTA = rtsp.AccessUnit(b"\x00\x00\x00\x01\x41", False, 2)


class _FakeRtsp:
    def __init__(self, url: str, **kwargs) -> None:
        self.url = url
        self.opened = self.closed = False
        self.units: list = [_KEY]  # an exception in the list is raised there

    silent = 0  # number of clients that time out before any frame

    def open(self) -> None:
        self.opened = True

    def access_units(self, stop):
        if _FakeRtsp.silent:
            _FakeRtsp.silent -= 1
            raise rtsp.RtspError("the dashcam stopped sending")
        for unit in self.units:
            if isinstance(unit, Exception):
                raise unit
            yield unit

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("camera", "sensors", "shown"),
    [("front", [], 3), ("rear", ["1"], 1), ("cabin", ["2"], 1)],
)
def test_rtsp_camera_choice(monkeypatch, camera: str, sensors: list[str], shown: int) -> None:
    """Like the app: the stream starts on the front camera and switches once it plays.

    Frames from before the switch are not shown, and the front camera is put back at the end.
    """
    conn = _connection()
    conn._cgi_base, conn._connect_key = "http://127.0.0.1:1", "key"
    chosen: list[str] = []
    monkeypatch.setattr(handshake, "select_sensor", lambda base, key, sensor, **kw: chosen.append(sensor))
    monkeypatch.setattr(rtsp, "RtspClient", _FakeRtsp)
    monkeypatch.setattr(dashcam, "SENSOR_SWITCH_SETTLE", 0)
    monkeypatch.setattr(conn, "map_port", lambda port: 40000 + port)

    conn._start_rtsp(camera)
    assert conn._rtsp.url == "rtsp://127.0.0.1:40554/livestream/12"
    assert conn._rtsp.opened
    assert chosen == []  # nothing switched before the video flows
    conn._rtsp.units = [_KEY, _DELTA, _KEY]
    frames = list(conn._rtsp_frames(threading.Event()))
    assert len(frames) == shown
    assert frames[0].keyframe
    assert chosen == sensors
    conn._close_rtsp()
    conn._restore_sensor()
    conn._restore_sensor()  # only once
    assert chosen == sensors + (["0"] if sensors else [])


def test_rtsp_other_camera_needs_handshake() -> None:
    conn = _connection()
    with pytest.raises(DashcamError, match="needs the stream license handshake"):
        conn._select_sensor("1", "rear")
    with pytest.raises(DashcamError, match="needs the stream license handshake"):
        conn._start_rtsp("cabin")


@pytest.mark.parametrize(("silent", "frames"), [(0, 1), (2, 1), (3, 0)])
def test_rtsp_reopened_when_silent(monkeypatch, silent: int, frames: int) -> None:
    conn = _connection()
    monkeypatch.setattr(rtsp, "RtspClient", _FakeRtsp)
    _FakeRtsp.silent = silent
    conn._rtsp_url = "rtsp://127.0.0.1:1/livestream/12"
    conn._rtsp_camera = "front"
    conn._rtsp = _FakeRtsp(conn._rtsp_url)
    stop = threading.Event()
    got = []
    if frames:
        got = list(conn._rtsp_frames(stop))
    else:
        with pytest.raises(DashcamError, match="stopped sending"):
            list(conn._rtsp_frames(stop))
    assert len(got) == frames
    _FakeRtsp.silent = 0


def test_rtsp_silent_other_camera_is_explained(monkeypatch) -> None:
    conn = _connection()
    monkeypatch.setattr(rtsp, "RtspClient", _FakeRtsp)
    _FakeRtsp.silent = 3
    conn._rtsp_url, conn._rtsp_camera = "rtsp://127.0.0.1:1/livestream/12", "rear"
    conn._rtsp = _FakeRtsp(conn._rtsp_url)
    with pytest.raises(DashcamError, match="no video from the rear camera"):
        list(conn._rtsp_frames(threading.Event()))
    _FakeRtsp.silent = 0


def test_rtsp_silent_after_the_switch(monkeypatch) -> None:
    """The front camera played, the rear one never came: say which camera is missing."""
    conn = _connection()
    conn._cgi_base, conn._connect_key = "http://127.0.0.1:1", "key"
    monkeypatch.setattr(handshake, "select_sensor", lambda *a, **kw: None)
    monkeypatch.setattr(dashcam, "SENSOR_SWITCH_SETTLE", 0)
    conn._rtsp_url, conn._rtsp_camera, conn._switch_to = "rtsp://127.0.0.1:1/livestream/12", "rear", "1"
    conn._rtsp = _FakeRtsp(conn._rtsp_url)
    conn._rtsp.units = [_KEY, _DELTA, rtsp.RtspError("no data for 10 s")]
    with pytest.raises(DashcamError, match=r"no video from the rear camera: the dashcam stopped .* \(no data"):
        list(conn._rtsp_frames(threading.Event()))
    assert conn._sensor_changed


@pytest.mark.parametrize("camera", ["front", "rear"])
@pytest.mark.parametrize(("sensor", "chosen"), [("0", []), ("1", ["0"]), (None, [])])
def test_stream_starts_on_the_front_camera(monkeypatch, camera, sensor, chosen: list[str]) -> None:
    """A session left on another camera is put back on the front one before the stream opens."""
    conn = _connection()
    conn._cgi_base, conn._connect_key = "http://127.0.0.1:1", "key"
    state = {"backcam": "1"} if sensor is None else {"backcam": "1", "sensor": sensor}
    monkeypatch.setattr(handshake, "get_dvr_state", lambda base, key: state)
    calls: list[str] = []
    monkeypatch.setattr(handshake, "select_sensor", lambda base, key, s, **kw: calls.append(s))
    monkeypatch.setattr(dashcam, "SENSOR_SWITCH_SETTLE", 0)
    conn._check_camera(camera)
    assert calls == chosen
    assert conn._sensor_changed is False


def test_license_turns_the_av_switch_on(monkeypatch) -> None:
    conn = _connection()
    conn.user_id, conn.public_key = 1, "key"
    monkeypatch.setattr(conn, "map_port", lambda port: 40000 + port)
    lic = {"getstream": "1", "remote_switch_enable": "1"}
    monkeypatch.setattr(handshake, "authorize_stream", lambda *args: ("connect-key", lic))
    conn.authorize_stream()
    assert conn._av_switch is True
    lic["remote_switch_enable"] = "0"
    conn.authorize_stream()
    assert conn._av_switch is False


@pytest.mark.parametrize(
    ("camera", "av_switch"), [("front", True), ("front", False), ("rear", False), ("cabin", False)]
)
def test_tunnel_rtsp_cameras(monkeypatch, camera: str, av_switch: bool) -> None:
    """Through the tunnel: front always over RTSP, the others too without the AV switch."""
    conn = _connection()
    conn._av_switch = av_switch
    conn._cgi_base, conn._connect_key = "http://127.0.0.1:1", "key"
    monkeypatch.setattr(conn, "authorize_stream", lambda: None)
    monkeypatch.setattr(conn, "_check_camera", lambda cam: None)
    monkeypatch.setattr(conn, "map_port", lambda port: 40000 + port)
    monkeypatch.setattr(rtsp, "RtspClient", _FakeRtsp)
    conn.start_video(camera)
    assert conn._rtsp is not None and conn._rtsp_camera == camera
    assert conn._front_av is None and conn._av is None

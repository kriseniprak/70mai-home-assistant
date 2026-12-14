"""Live view and settings of a 70mai dashcam over its 4G connection.

Same sequence as the 70mai app v4.6.0 (``com.banyac.p2pmanager.g`` / ``.j`` /
``.b``), on our own implementation of the TUTK protocol (:mod:`.iotc`,
:mod:`.tunnel`, :mod:`.av`):

1. IOTC session with the UID of the dashcam (auth key ``"00000000"``).
2. ``"tunnelav"`` on channel 1 tells the dashcam that both the tunnel and the AV
   channels will be used; it answers by opening the tunnel on channel 2.
3. Tunnel login with the token issued by the 70mai cloud, then the CGI handshake
   on port 80 (:mod:`.handshake`).
4. Front camera: RTSP on port 554 through the tunnel.
5. Rear and cabin cameras: AV client on channel 3 (identity ``terry``, token
   ``xiaoming``), IOCTRL ``0x1FF`` starts the video, ``0x900`` with ``[1]`` or
   ``[2]`` opens AV channel 4 or 5.
6. The AV frames are raw H.264/H.265 Annex-B; byte 2 of the frame info is 1 for
   key frames.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
import contextlib
from dataclasses import dataclass
import logging
import queue
import threading
import time
from typing import Any

from . import handshake, rtsp, settings
from .av import AvClient
from .iotc import DashcamError, IotcSession
from .tunnel import Tunnel

_LOGGER = logging.getLogger(__name__)

MODE_CHANNEL = 1
TUNNEL_CHANNEL = 2
MODE_TUNNEL_AV = b"tunnelav"  # the T800 closes the tunnel with "p2ptunnel"
MODE_INTERVAL = 0.01
TUNNEL_OPEN_TIMEOUT = 10
TUNNEL_LOGIN_TIMEOUT = 30
DASHCAM_HTTP_PORT = 80
DASHCAM_RTSP_PORT = 554
# The app's RTSP player (models without AV switching): livestream/12 shows the
# sensor chosen with setwifistream.cgi ("0" front, "1" rear, "2" cabin) while it
# plays. The T800 (remote_switch_enable=1) stops the video after the switch: its
# app shows every camera on the AV channels. livestream/13 is a secondary stream
# of the front camera, used by the app only for some Wi-Fi models.
RTSP_PATH = "livestream/12"
FRONT_SENSOR = "0"
CAMERA_SENSORS = {"front": FRONT_SENSOR, "rear": "1", "cabin": "2"}
SENSOR_RESET_TIMEOUT = 3
# Fields of getdvrstate.cgi worth a log line (no position data).
DVR_STATE_KEYS = ("backcam", "backcammodel", "internal_record_enable", "sensor", "parking", "rec", "acc")
# Time for the dashcam to move the stream to another sensor (the app waits 2 s).
SENSOR_SWITCH_SETTLE = 2
# A switched stream without a key frame by then is given up (it costs live quota).
SENSOR_SWITCH_TIMEOUT = 15
RTSP_REOPEN_ATTEMPTS = 2
AV_CHANNEL_FRONT = 3
AV_IDENTITY = "terry"
AV_TOKEN = "xiaoming"
AV_START_TIMEOUT = 20

IOTYPE_START_VIDEO = 0x1FF
IOTYPE_STOP_VIDEO = 0x2FF
IOTYPE_OPEN_CHANNEL = 0x900  # payload [1] -> AV channel 4, [2] -> AV channel 5
# Cameras other than the front one, as the app's 4G live opens them:
# IOCTRL 0x900 on the front AV client, then an AV client on the channel.
AV_CAMERAS = {"rear": (b"\x01", AV_CHANNEL_FRONT + 1), "cabin": (b"\x02", AV_CHANNEL_FRONT + 2)}
# No frame on an AV channel by then ends the session (it costs live quota).
AV_FIRST_FRAME_TIMEOUT = 15
AV_STALL_TIMEOUT = 10
STOP_VIDEO_TIMEOUT = 1
# Before switching to the rear/cabin camera, wait this long for the front one:
# on a parked T800 a switch sent before the front video flows is ignored.
FRONT_BEFORE_SWITCH_TIMEOUT = 10

CONNECT_TIMEOUT = 20
CONNECT_ATTEMPTS = 3
RETRY_DELAY = 3
RETRY_DELAY_OFFLINE = 5

CODEC_NAMES = {0x4E: "h264", 0x50: "h265", 0x4F: "mjpeg"}


@dataclass(slots=True)
class Frame:
    data: bytes
    keyframe: bool
    codec: str | None
    timestamp: int


class DashcamConnection:
    """One session with a dashcam (blocking API, use from a thread).

    The network part runs on an event loop in a thread of its own, so that Home
    Assistant and the acknowledgements do not delay each other.
    """

    # Sensor to switch the running RTSP stream to, once the video flows.
    _switch_to: str | None = None
    # The stream license allows the AV switch (remote_switch_enable=1, the T800):
    # like the app, the rear and cabin cameras then play on AV channels 4/5.
    _av_switch = False
    # Camera of the session.
    _camera = "front"

    def __init__(
        self,
        uid: str,
        token: str,
        region: str | None,
        *,
        user_id: int | str | None = None,
        public_key: str | None = None,
    ) -> None:
        self.uid = uid
        self.token = token
        self.region = region
        self.user_id = user_id
        self.public_key = public_key
        self._aborted = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session: IotcSession | None = None
        self._tunnel: Tunnel | None = None
        self._front_av: AvClient | None = None
        self._av: AvClient | None = None
        self._rtsp: rtsp.RtspClient | None = None
        self._rtsp_url = ""
        self._rtsp_camera = "front"
        self._cgi_base: str | None = None
        self._connect_key: str | None = None
        self._sensor_changed = False

    @property
    def connection_mode(self) -> str | None:
        """Path of the packets and kind of video, such as ``p2p+rtsp``."""
        mode = self._session.mode if self._session else None
        if mode is None:
            return None
        if self._rtsp is not None:
            return f"{mode}+rtsp"
        return f"{mode}+av" if self._av else mode

    # -- network thread -------------------------------------------------- #

    def _start_network(self) -> None:
        self._loop = asyncio.SelectorEventLoop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="dashcam-io", daemon=True)
        self._thread.start()

    def _stop_network(self) -> None:
        if self._loop is None or self._thread is None:
            return
        self._run(self._shutdown())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
        self._loop = self._thread = None

    def abort(self) -> None:
        """Make a connection that is being opened fail now (from any thread)."""
        self._aborted = True
        loop = self._loop
        if loop is not None:
            with contextlib.suppress(RuntimeError):  # closed meanwhile
                loop.call_soon_threadsafe(self._end_session)

    def _end_session(self) -> None:
        if self._session is not None:
            self._session.end(DashcamError("stopped", fatal=True))

    def _run[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    # -- connection ------------------------------------------------------ #

    def connect(
        self,
        timeout: float = CONNECT_TIMEOUT,
        attempts: int = CONNECT_ATTEMPTS,
        stop: threading.Event | None = None,
    ) -> None:
        """Open the session and the tunnel, retrying like the app does.

        On a failure the app closes everything and starts again after 3 s (5 s
        when the dashcam is offline).
        """
        for attempt in range(1, attempts + 1):
            try:
                self._connect_once(timeout)
                return
            except DashcamError as err:
                self.close()
                if attempt == attempts or err.fatal or (stop is not None and stop.is_set()):
                    raise
                delay = RETRY_DELAY_OFFLINE if err.offline else RETRY_DELAY
                _LOGGER.debug("Attempt %d/%d failed (%s): retrying in %d s", attempt, attempts, err, delay)
                if stop is not None:
                    if stop.wait(delay):
                        raise
                else:
                    time.sleep(delay)

    def _connect_once(self, timeout: float) -> None:
        _LOGGER.debug("Connecting to %s (region %s)", self.uid[:6] + "…", self.region)
        started = time.monotonic()
        self._start_network()
        self._run(self._open(timeout))
        _LOGGER.debug("Connected (%s) in %.1f s", self.connection_mode, time.monotonic() - started)

    async def _open(self, timeout: float) -> None:
        if self._aborted:
            raise DashcamError("stopped", fatal=True)
        self._session = session = IotcSession(self.uid, self.region)
        await session.connect(timeout)
        self._tunnel = tunnel = Tunnel(session, TUNNEL_CHANNEL)
        # Channels do not guarantee delivery: repeat until the dashcam reacts.
        deadline = time.monotonic() + TUNNEL_OPEN_TIMEOUT
        while not tunnel.rdt.heard:
            if session.closed.is_set() or time.monotonic() > deadline:
                raise session.close_reason or DashcamError("the dashcam does not open the tunnel")
            session.send(MODE_CHANNEL, MODE_TUNNEL_AV)
            await asyncio.sleep(MODE_INTERVAL)
        await tunnel.login(self.token, TUNNEL_LOGIN_TIMEOUT)

    def map_port(self, remote_port: int) -> int:
        """Map a TCP port of the dashcam on a free local port through the tunnel."""
        if self._tunnel is None:
            raise DashcamError("no tunnel to the dashcam")
        local_port = self._run(self._tunnel.map_port(remote_port))
        _LOGGER.debug("Dashcam port %d mapped on 127.0.0.1:%d", remote_port, local_port)
        return local_port

    def close(self) -> None:
        self._close_rtsp()
        self._restore_sensor()
        self._stop_network()

    async def _shutdown(self) -> None:
        clients = [client for client in {self._front_av, self._av} if client]
        session, tunnel = self._session, self._tunnel
        self._front_av = self._av = self._tunnel = self._session = None
        for client in clients:
            client.ioctrl(IOTYPE_STOP_VIDEO, bytes(8))
        await asyncio.gather(*(client.drain(STOP_VIDEO_TIMEOUT) for client in clients))
        for client in clients:
            client.stop()
        if tunnel:
            await tunnel.close()
        if session:
            await session.close()
        left = asyncio.all_tasks() - {asyncio.current_task()}
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)
        await asyncio.get_running_loop().shutdown_default_executor()

    # -- CGI API --------------------------------------------------------- #

    def authorize_stream(self) -> None:
        """HTTP handshake of the app (connect key + stream license) before the AV stream."""
        missing = [name for name, value in (("user id", self.user_id), ("public key", self.public_key)) if not value]
        if missing:
            _LOGGER.warning("Skipping the stream license handshake: no %s from Home Assistant", " and ".join(missing))
            return
        port = self.map_port(DASHCAM_HTTP_PORT)
        self._cgi_base = f"http://127.0.0.1:{port}"
        try:
            self._connect_key, lic = handshake.authorize_stream(self._cgi_base, self.user_id, self.public_key)
        except handshake.HandshakeError as err:
            raise DashcamError(f"stream license ({err})") from err
        self._av_switch = lic.get("remote_switch_enable") == "1"

    @property
    def cgi_ready(self) -> bool:
        return bool(self._cgi_base and self._connect_key)

    def open_cgi(self) -> None:
        """Log in to the CGI API of the dashcam without starting a video."""
        if self.cgi_ready:
            return
        if not (self.user_id and self.public_key):
            raise DashcamError("settings (no user id or public key from Home Assistant)")
        self._cgi_base = f"http://127.0.0.1:{self.map_port(DASHCAM_HTTP_PORT)}"
        try:
            self._connect_key = handshake.confirm_secret_key(self._cgi_base, self.user_id, self.public_key)
        except handshake.HandshakeError as err:
            raise DashcamError(f"settings login ({err})") from err

    def settings(self, changes: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        """Change the given settings; return all the settings and the errors by name."""
        if not (self._cgi_base and self._connect_key):
            raise DashcamError("settings (not logged in)")
        try:
            return settings.apply_changes(self._cgi_base, self._connect_key, changes)
        except handshake.HandshakeError as err:
            raise DashcamError(f"settings ({err})") from err

    # -- video ----------------------------------------------------------- #

    def start_video(self, camera: str = "front") -> None:
        self._camera = camera
        self.authorize_stream()
        self._check_camera(camera)
        if camera not in AV_CAMERAS or not self._av_switch:
            # The front camera plays over RTSP (first frame in about 1 s, AV
            # channel 3 needs about 5 s when parked); so do the other cameras on
            # models without the AV switch (setwifistream.cgi).
            try:
                self._start_rtsp(camera)
            except (OSError, rtsp.RtspError) as err:
                self._close_rtsp()
                raise DashcamError(f"RTSP stream ({err})") from err
            return
        self._front_av = self._start_av(AV_CHANNEL_FRONT)
        # The app switches only from a front camera that already plays.
        self._wait_for_video(self._front_av, FRONT_BEFORE_SWITCH_TIMEOUT)
        self._front_av.muted = True
        payload, channel = AV_CAMERAS[camera]
        self._ioctrl(self._front_av, IOTYPE_OPEN_CHANNEL, payload)
        self._av = self._start_av(channel)
        _LOGGER.debug("Streaming %s camera on AV channel %d", camera, channel)

    def _start_av(self, channel: int) -> AvClient:
        """Log in on an AV channel and start its video."""
        if self._session is None:
            raise DashcamError("no session with the dashcam")
        client = AvClient(self._session, channel, AV_IDENTITY, AV_TOKEN)
        self._run(client.start(AV_START_TIMEOUT))
        self._ioctrl(client, IOTYPE_START_VIDEO, bytes(8))
        return client

    def _ioctrl(self, client: AvClient, io_type: int, payload: bytes) -> None:
        assert self._loop is not None
        self._loop.call_soon_threadsafe(client.ioctrl, io_type, payload)

    def _check_camera(self, camera: str) -> None:
        """Read the dashcam state: is ``camera`` on, does the stream start on the front camera?"""
        if not (self._cgi_base and self._connect_key):
            return
        try:
            state = handshake.get_dvr_state(self._cgi_base, self._connect_key)
        except handshake.HandshakeError as err:
            _LOGGER.warning("Cannot read the dashcam state (%s)", err)
            return
        _LOGGER.debug("Dashcam state: %s", {k: state[k] for k in DVR_STATE_KEYS if k in state})
        if reason := handshake.camera_unavailable(state, camera):
            raise DashcamError(reason)
        if state.get("sensor") not in (None, FRONT_SENSOR):
            # A session that ended without cleanup (Home Assistant killed, network
            # lost) leaves livestream/12 on another camera, where it is silent.
            _LOGGER.debug("The stream shows sensor %s: putting it back on the front camera", state["sensor"])
            self._select_sensor(FRONT_SENSOR, camera)
            self._sensor_changed = False
            time.sleep(SENSOR_SWITCH_SETTLE)

    def _wait_for_video(self, client: AvClient, timeout: float) -> bool:
        """Wait until a frame arrives (dropped) or ``timeout`` seconds pass."""
        started = time.monotonic()
        while (left := started + timeout - time.monotonic()) > 0:
            try:
                frame = client.frames.get(timeout=min(left, 0.2))
            except queue.Empty:
                if self._session is None or self._session.closed.is_set():
                    break
                continue
            if frame.data is not None:
                _LOGGER.debug("Front camera video after %.1f s", time.monotonic() - started)
                return True
        _LOGGER.debug("No front camera video in %.0f s: switching anyway", timeout)
        return False

    def read_frames(self, stop: threading.Event):
        """Yield frames until ``stop`` is set or the session ends."""
        if self._rtsp is not None:
            yield from self._rtsp_frames(stop)
        elif self._av is not None and self._session is not None:
            yield from self._av_frames(self._session, self._av, stop)

    def _av_frames(self, session: IotcSession, client: AvClient, stop: threading.Event):
        skip_until_key = True
        received = 0
        started = last = time.monotonic()
        while not stop.is_set():
            try:
                frame = client.frames.get(timeout=0.2)
            except queue.Empty:
                if session.closed.is_set():
                    raise session.close_reason or DashcamError("session closed") from None
                if not received and time.monotonic() - started >= AV_FIRST_FRAME_TIMEOUT:
                    raise DashcamError(
                        f"no video from the {self._camera} camera on AV channel {client.channel}"
                        f" in {AV_FIRST_FRAME_TIMEOUT} s"
                    ) from None
                if received and time.monotonic() - last >= AV_STALL_TIMEOUT:
                    raise DashcamError(f"the dashcam stopped sending the {self._camera} camera") from None
                continue
            if frame.data is None:
                skip_until_key = True
                continue
            info = frame.info
            received += 1
            last = time.monotonic()
            if received == 1:
                size, shown = len(frame.data), info[:16].hex(" ")
                _LOGGER.debug("First frame on AV channel %d: %d bytes, info %s", client.channel, size, shown)
            keyframe = len(info) >= 3 and info[2] == 1
            if skip_until_key and not keyframe:
                continue
            skip_until_key = False
            codec = CODEC_NAMES.get(int.from_bytes(info[0:2], "little")) if len(info) >= 2 else None
            timestamp = int.from_bytes(info[12:16], "little") if len(info) >= 16 else 0
            yield Frame(frame.data, keyframe, codec, timestamp)

    def _start_rtsp(self, camera: str) -> None:
        """Play the RTSP stream of the dashcam (port 554) mapped through the tunnel.

        Like the app, the stream starts on the front camera and another camera
        is chosen while it plays: a stream opened on another sensor stays silent.
        """
        sensor = CAMERA_SENSORS.get(camera, FRONT_SENSOR)
        if sensor != FRONT_SENSOR and not (self._cgi_base and self._connect_key):
            raise DashcamError(f"the {camera} camera needs the stream license handshake")
        self._rtsp_camera = camera
        self._switch_to = None if sensor == FRONT_SENSOR else sensor
        port = self.map_port(DASHCAM_RTSP_PORT)
        path = RTSP_PATH
        self._rtsp_url = f"rtsp://127.0.0.1:{port}/{path}"
        client = rtsp.RtspClient(self._rtsp_url)
        self._rtsp = client
        client.open()
        _LOGGER.debug("Streaming %s camera over RTSP (%s)", camera, path)

    def _select_sensor(self, sensor: str, camera: str) -> None:
        if not (self._cgi_base and self._connect_key):
            raise DashcamError(f"the {camera} camera needs the stream license handshake")
        try:
            handshake.select_sensor(self._cgi_base, self._connect_key, sensor)
        except handshake.HandshakeError as err:
            raise DashcamError(f"cannot switch the stream to the {camera} camera ({err})") from err
        self._sensor_changed = True

    def _restore_sensor(self) -> None:
        """Leave the second stream on the front camera, like the app finds it."""
        if not (self._sensor_changed and self._cgi_base and self._connect_key):
            return
        self._sensor_changed = False
        try:
            handshake.select_sensor(self._cgi_base, self._connect_key, FRONT_SENSOR, timeout=SENSOR_RESET_TIMEOUT)
        except handshake.HandshakeError as err:
            _LOGGER.debug("Cannot put the stream back on the front camera: %s", err)

    def _close_rtsp(self) -> None:
        if self._rtsp is not None:
            self._rtsp.close()
            self._rtsp = None

    def _rtsp_frames(self, stop: threading.Event):
        assert self._rtsp is not None
        received = shown = 0
        reopen = RTSP_REOPEN_ATTEMPTS
        show_after = 0.0
        skipped: dict[str, int] = {}
        while True:
            try:
                for unit in self._rtsp.access_units(stop):
                    received += 1
                    if received == 1:
                        _LOGGER.debug("First RTSP frame: %d bytes, key frame %s", len(unit.data), unit.keyframe)
                    if self._switch_to:
                        # The front camera plays: now move the stream, like the app's button.
                        sensor, self._switch_to = self._switch_to, None
                        _LOGGER.debug("Video flowing: switching the stream to the %s camera", self._rtsp_camera)
                        started = time.monotonic()
                        self._select_sensor(sensor, self._rtsp_camera)
                        _LOGGER.debug("Stream switch answered in %.1f s", time.monotonic() - started)
                        show_after = time.monotonic() + SENSOR_SWITCH_SETTLE
                        continue
                    if show_after and not shown and (time.monotonic() < show_after or not unit.keyframe):
                        # What comes while we wait: NAL header bytes of each unit.
                        kind = " ".join(f"{nal[0]:02x}" for nal in unit.data.split(rtsp.START_CODE) if nal)[:20]
                        skipped[kind] = skipped.get(kind, 0) + 1
                        if time.monotonic() > show_after - SENSOR_SWITCH_SETTLE + SENSOR_SWITCH_TIMEOUT:
                            raise rtsp.RtspError(f"no key frame after the switch, NAL headers {skipped}")
                        continue
                    shown += 1
                    if shown == 1 and show_after:
                        _LOGGER.debug("First %s camera frame: %d bytes", self._rtsp_camera, len(unit.data))
                    yield Frame(unit.data, unit.keyframe, "h264", unit.timestamp)
                return
            except (OSError, rtsp.RtspError) as err:
                if received or not reopen or stop.is_set():
                    if not shown and self._rtsp_camera != "front":
                        # Seen on a T800: after setwifistream only RTCP comes. Its
                        # app shows that camera on AV channel 4/5 instead.
                        why = ": the dashcam stopped the video after the switch" if show_after else ""
                        err = rtsp.RtspError(f"no video from the {self._rtsp_camera} camera{why} ({err})")
                    raise DashcamError(f"RTSP stream ({err})") from err
                reopen -= 1
                _LOGGER.debug("No video yet (%s): reopening the RTSP stream", err)
                self._close_rtsp()
                stop.wait(1)
                self._rtsp = rtsp.RtspClient(self._rtsp_url)
                try:
                    self._rtsp.open()
                except (OSError, rtsp.RtspError) as open_err:
                    raise DashcamError(f"RTSP stream ({open_err})") from open_err


def settings_once(conn: DashcamConnection, changes: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Change and read the settings over a connection without video."""
    try:
        conn.connect()
        conn.open_cgi()
        return conn.settings(changes)
    finally:
        with contextlib.suppress(Exception):
            conn.close()

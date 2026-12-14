"""Remote live view of 4G dashcams.

The 70mai app streams the 4G live view over ThroughTek (TUTK/Kalay) P2P.
Recovered sequence (``com.banyac.dashcam.manager.q0`` / ``com.banyac.p2pmanager``):

1. ``getDashcamStatus``; status 3/4 (sleep/standby) requires a wake-up via the
   cloud WebSocket (type 200005), then polling until status is 1/2.
2. ``getTutkToken`` returns ``tutkUID``, ``tutkToken``, ``region`` and the
   remaining live quota ``remainingTs`` (ms).
3. TUTK session with ``tutkUID``, tunnel to the dashcam ports 80/554 opened with
   ``tutkToken``, then the video over RTSP (front) or on an AV channel.
4. ``/dashcamApi/living`` every ~10 s with the elapsed milliseconds: the
   server decrements the live quota and the app stops at zero.

Steps 1, 2 and 4 run here, step 3 in :mod:`.p2p`. go2rtc plays the resulting raw
H.264/H.265 from :mod:`.stream_view`.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback

from .api import MaiError, MaiLiveError
from .api.const import LIVE_HEARTBEAT_CAP_MS, LIVE_HEARTBEAT_SECONDS
from .p2p import DashcamConnection, DashcamError, LiveFeed, LiveStopped, settings_once
from .stream_view import async_publish, async_stream_url, async_withdraw

if TYPE_CHECKING:
    from .api.models import TutkToken
    from .coordinator import SeventyMaiCoordinator

_LOGGER = logging.getLogger(__name__)

VIEWER_GRACE = 30  # seconds for the first viewer to come

STATE_IDLE = "idle"
STATE_WAKING = "waking"
STATE_CONNECTING = "connecting"
STATE_STREAMING = "streaming"
STATE_ERROR = "error"


@dataclass
class LiveSession:
    """A running live session."""

    device_id: str
    feed: LiveFeed
    stream_id: str
    stream_url: str
    started: float
    last_beat: float
    heartbeat: asyncio.Task[None] | None = None
    settings_read: bool = False


class LiveManager:
    """Starts and stops live sessions, and opens connections for the settings."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: SeventyMaiCoordinator,
        camera: str,
        max_minutes: int,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.camera = camera
        self.max_seconds = max(60, int(max_minutes) * 60)
        self._sessions: dict[str, LiveSession] = {}
        self._starting: dict[str, LiveFeed] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._shut_down = False

    def is_active(self, device_id: str) -> bool:
        return device_id in self._sessions

    @property
    def idle_stream_url(self) -> str:
        """A URL with the scheme of the real streams, for provider probing only."""
        return async_stream_url(self.hass, "idle")

    def stream_url(self, device_id: str) -> str | None:
        session = self._sessions.get(device_id)
        return session.stream_url if session else None

    # ------------------------------------------------------------------ #

    @callback
    def _set_state(self, device_id: str, state: str, error: str | None = None) -> None:
        data = (self.coordinator.data or {}).get(device_id)
        if data is None:
            return
        data.live_state = state
        data.live_error = error
        data.live_stream_url = self.stream_url(device_id)
        self.coordinator.async_update_listeners()

    @callback
    def _set_remaining(self, device_id: str, remaining: int | None) -> None:
        data = (self.coordinator.data or {}).get(device_id)
        if data is not None and remaining is not None:
            data.live_remaining_ms = remaining
            self.coordinator.async_update_listeners()

    async def _user_id(self) -> int | None:
        try:
            return await self.coordinator.client.get_user_id()
        except MaiError as err:
            _LOGGER.debug("Cannot read the account user id: %s", err)
            return None

    def _public_key(self, device_id: str) -> str | None:
        state = (self.coordinator.data or {}).get(device_id)
        return state.device.wifi_public_key if state is not None else None

    async def _connection(self, device_id: str) -> DashcamConnection:
        """A connection to open, with fresh credentials from the cloud."""
        token = await self._token(device_id)
        user_id = await self._user_id()
        # User id and RSA key of the dashcam: the app logs in to the dashcam with them.
        return DashcamConnection(
            token.uid, token.token, token.region, user_id=user_id, public_key=self._public_key(device_id)
        )

    # ------------------------------------------------------------------ #

    async def async_start(self, device_id: str, camera: str | None = None) -> str:
        """Start (or reuse) a live session; returns the stream URL.

        Without ``camera`` a running session is reused whatever its camera,
        otherwise the camera chosen in the options is started.
        """
        lock = self._locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            session = self._sessions.get(device_id)
            if session and camera in (None, session.feed.camera):
                return session.stream_url
            if session is not None:
                await self.async_stop(device_id)  # another camera was asked for
            try:
                self._set_state(device_id, STATE_WAKING)
                await self.coordinator.async_wake_up(device_id)
                self._set_state(device_id, STATE_CONNECTING)
                feed = await self._async_open_feed(device_id, camera or self.camera)
            except LiveStopped as err:
                self._set_state(device_id, STATE_IDLE)
                raise MaiLiveError(str(err)) from err
            except (MaiError, DashcamError) as err:
                self._set_state(device_id, STATE_ERROR, str(err))
                raise MaiLiveError(str(err)) from err
            except asyncio.CancelledError:
                self._set_state(device_id, STATE_IDLE)
                raise
            now = time.monotonic()
            stream_id = async_publish(self.hass, feed)
            url = async_stream_url(self.hass, stream_id)
            session = LiveSession(device_id, feed, stream_id, url, started=now, last_beat=now)
            self._sessions[device_id] = session
            session.heartbeat = self.coordinator.config_entry.async_create_background_task(
                self.hass, self._async_heartbeat(session), f"70mai live heartbeat {device_id}"
            )
            self._set_state(device_id, STATE_STREAMING)
            return url

    async def _async_open_feed(self, device_id: str, camera: str) -> LiveFeed:
        feed = LiveFeed(await self._connection(device_id), camera)
        if self._shut_down:
            raise MaiLiveError("the integration is being unloaded")
        self._starting[device_id] = feed
        try:
            await feed.start()
        finally:
            del self._starting[device_id]
        return feed

    async def _token(self, device_id: str) -> TutkToken:
        token = await self.coordinator.client.get_tutk_token(device_id)
        self._set_remaining(device_id, token.remaining_ms)
        if token.remaining_ms is not None and token.remaining_ms <= 0:
            raise MaiLiveError("live-view quota exhausted for today")
        return token

    async def async_settings(self, device_id: str, changes: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        """Write dashcam settings and read them all; return (values, errors by name).

        Uses the running live view or opens a connection without video. The
        app counts the time spent in its settings page as live time: so does
        this connection.
        """
        async with self._locks.setdefault(device_id, asyncio.Lock()):
            session = self._sessions.get(device_id)
            try:
                if session:
                    values, errors = await self.hass.async_add_executor_job(session.feed.conn.settings, changes)
                else:
                    await self.coordinator.async_wake_up(device_id)
                    conn = await self._connection(device_id)
                    started = time.monotonic()
                    values, errors = await self.hass.async_add_executor_job(settings_once, conn, changes)
                    elapsed = min(int((time.monotonic() - started) * 1000), LIVE_HEARTBEAT_CAP_MS)
                    with contextlib.suppress(MaiError):
                        self._set_remaining(device_id, await self.coordinator.client.living(device_id, elapsed))
            except (DashcamError, OSError) as err:
                raise MaiLiveError(str(err)) from err
        if not values:
            raise MaiLiveError("the dashcam returned no settings")
        return values, errors

    async def _async_heartbeat(self, session: LiveSession) -> None:
        """Report the live time to the cloud; stop on quota/limit/idle."""
        client = self.coordinator.client
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(session.feed.ended.wait(), LIVE_HEARTBEAT_SECONDS)
                    break  # the dashcam ended it
                now = time.monotonic()
                elapsed = min(int((now - session.last_beat) * 1000), LIVE_HEARTBEAT_CAP_MS)
                session.last_beat = now
                try:
                    remaining = await client.living(session.device_id, elapsed)
                except MaiError as err:
                    _LOGGER.debug("Live heartbeat failed: %s", err)
                    remaining = None
                self._set_remaining(session.device_id, remaining)
                if remaining is not None and remaining <= 0:
                    _LOGGER.info("70mai live quota exhausted, stopping the live view")
                    break
                if now - session.started > self.max_seconds:
                    _LOGGER.debug("Live view reached the configured maximum duration")
                    break
                if now - session.started > VIEWER_GRACE and not session.feed.viewers:
                    _LOGGER.debug("Nobody is watching the live view any more")
                    break
                if not session.settings_read and self.coordinator.settings:
                    session.settings_read = True  # once per live view, at no extra cost
                    try:
                        await self.coordinator.settings.async_refresh(session.device_id)
                    except MaiError as err:
                        _LOGGER.debug("Cannot read the dashcam settings: %s", err)
        except asyncio.CancelledError:
            raise
        finally:
            if self._sessions.get(session.device_id) is session:
                self.hass.async_create_task(self.async_stop(session.device_id, from_heartbeat=True))

    async def async_stop(self, device_id: str, *, from_heartbeat: bool = False) -> None:
        if feed := self._starting.get(device_id):
            await feed.stop()  # async_start reports it
            return
        session = self._sessions.pop(device_id, None)
        if session is None:
            return
        if session.heartbeat and not from_heartbeat:
            session.heartbeat.cancel()
        elapsed = min(int((time.monotonic() - session.last_beat) * 1000), LIVE_HEARTBEAT_CAP_MS)
        async_withdraw(self.hass, session.stream_id)
        error = session.feed.error
        await session.feed.stop()
        if elapsed > 0:
            with contextlib.suppress(MaiError):
                self._set_remaining(device_id, await self.coordinator.client.living(device_id, elapsed))
        self._set_state(device_id, STATE_IDLE, error)

    async def async_shutdown(self) -> None:
        self._shut_down = True
        for device_id in [*self._starting, *self._sessions]:
            await self.async_stop(device_id)

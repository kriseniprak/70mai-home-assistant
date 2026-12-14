"""The video of one live view, from the dashcam connection to its viewers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
import logging
import threading
from typing import Any

from .dashcam import DashcamConnection, Frame
from .iotc import DashcamError

_LOGGER = logging.getLogger(__name__)

# Up to 3 connection attempts plus the first frame.
START_TIMEOUT = 170
STOP_TIMEOUT = 10
MAX_GOP = 300  # frames kept for new viewers
MAX_BACKLOG = 120  # frames waiting for a slow viewer


class LiveStopped(DashcamError):
    """Someone stopped the live view before the first frame."""


class LiveFeed:
    """Use it from one event loop; the connection works in its own threads."""

    def __init__(self, conn: DashcamConnection, camera: str) -> None:
        self.conn = conn
        self.camera = camera
        self.codec: str | None = None
        self.error: str | None = None
        self.stopped = False  # on request
        self.ended = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._settled = asyncio.Event()  # the first frame came, or it never will
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="70mai live", daemon=True)
        self._gop: list[bytes] = []
        # Frames to send by viewer, and the viewers that wait for a key frame.
        self._viewers: set[asyncio.Queue[bytes | None]] = set()
        self._behind: set[asyncio.Queue[bytes | None]] = set()

    @property
    def streaming(self) -> bool:
        return bool(self._gop) and not self.ended.is_set()

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    async def start(self) -> None:
        """Connect to the dashcam and wait for the first frame."""
        self._thread.start()
        try:
            async with asyncio.timeout(START_TIMEOUT):
                await self._settled.wait()
        except TimeoutError:
            self._halt()
            raise DashcamError("no video from the dashcam") from None
        except asyncio.CancelledError:
            self._halt()
            raise
        if self.stopped:
            raise LiveStopped("the live view was stopped")
        if not self.streaming:
            raise DashcamError(self.error or "the dashcam sent no video")

    async def stop(self) -> None:
        """End the live view, even while it is starting."""
        self.stopped = True
        self._halt()
        if self._thread.is_alive():
            await self._loop.run_in_executor(None, self._thread.join, STOP_TIMEOUT)

    async def frames(self) -> AsyncIterator[bytes]:
        """The video for one viewer, from the last key frame."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        for data in self._gop:
            queue.put_nowait(data)
        if self.ended.is_set():
            return
        self._viewers.add(queue)
        try:
            while (data := await queue.get()) is not None:
                yield data
        finally:
            self._viewers.discard(queue)
            self._behind.discard(queue)

    def _halt(self) -> None:
        self._stop.set()
        if not self.streaming:
            self.conn.abort()  # a stream that plays ends by itself, in order

    def _publish(self, frame: Frame) -> None:
        if frame.keyframe:
            self._gop = [frame.data]
        elif self._gop:
            self._gop.append(frame.data)
            if len(self._gop) > MAX_GOP:
                del self._gop[1:]
        else:
            return  # nothing can be shown before a key frame
        self.codec = frame.codec or self.codec
        self._settled.set()
        for queue in self._viewers:
            if queue.qsize() >= MAX_BACKLOG:
                while not queue.empty():
                    queue.get_nowait()
                self._behind.add(queue)
            if frame.keyframe:
                self._behind.discard(queue)
            if queue not in self._behind:
                queue.put_nowait(frame.data)

    def _finish(self, error: str | None) -> None:
        self.error = error
        self.ended.set()
        self._settled.set()
        for queue in self._viewers:
            queue.put_nowait(None)

    # -- connection thread ------------------------------------------------ #

    def _tell(self, function: Callable[..., None], *args: Any) -> None:
        with contextlib.suppress(RuntimeError):  # the event loop is closed
            self._loop.call_soon_threadsafe(function, *args)

    def _run(self) -> None:
        error: str | None = None
        try:
            self.conn.connect(stop=self._stop)
            self.conn.start_video(self.camera)
            for frame in self.conn.read_frames(self._stop):
                self._tell(self._publish, frame)
        except DashcamError as err:
            error = str(err)
            if not self._stop.is_set():
                _LOGGER.warning("Live view ended: %s", err)
        except Exception as err:
            error = repr(err)
            if not self._stop.is_set():
                _LOGGER.exception("Live view failed")
        finally:
            with contextlib.suppress(Exception):
                self.conn.close()
            self._tell(self._finish, error)

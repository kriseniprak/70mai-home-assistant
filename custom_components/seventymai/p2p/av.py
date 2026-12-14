"""Video channels of the dashcam over an IOTC session (the SDK's AV module).

A client logs in on its channel, sends IOCTRL commands (start the video, open
another camera) that are repeated until acknowledged, and receives the frames in
numbered chunks. Lost chunks are not sent again: the frame is dropped and the
picture restarts from the next key frame.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import queue
import secrets
import struct
import time

from .iotc import DashcamError, IotcSession

_LOGGER = logging.getLogger(__name__)

_VERSION = 0x0C
LOGIN, LOGIN_R = 0x0000, 0x2100
INTERNAL, IOCTRL = 0x1000, 0x7000
COUNTERS = 0x0009
# First byte of the frame chunks: audio, key frame, other frames.
_CHUNKS = (0x03, 0x05, 0x07)
_LAST_CHUNK, _EXTRA_HEADER = 0x01, 0x08

PROBE, PROBE_R = 0x22, 0x23

LOGIN_INTERVAL = 0.1
RESEND_INTERVAL = 0.1
RESEND_TIME = 10
# An incomplete frame is given up when this many newer ones have begun.
REORDER_FRAMES = 3
MAX_QUEUE = 400


@dataclass(slots=True)
class AvFrame:
    """A frame, or a gap when ``data`` is ``None``."""

    data: bytes | None
    info: bytes = b""


class _Assembly:
    __slots__ = ("chunks", "count", "info_size", "last", "previous")

    def __init__(self, count: int, previous: int) -> None:
        self.count = count
        self.previous = previous
        self.chunks: dict[int, bytes] = {}
        self.last: int | None = None
        self.info_size = 0

    @property
    def complete(self) -> bool:
        return self.last is not None and len(self.chunks) == self.count


class FrameAssembler:
    """Rebuild the frames, in order, from chunks that may be late or lost."""

    def __init__(self) -> None:
        self._frames: dict[int, _Assembly] = {}
        self._delivered: int | None = None

    def feed(self, packet: bytes) -> list[AvFrame]:
        flags = packet[1]
        offset = 16 if flags & _EXTRA_HEADER else 8
        if len(packet) < offset + 20:
            return []
        seq, count, number, size, _, previous, frame = struct.unpack_from("<HHHHHII", packet, offset + 2)
        if self._delivered is not None and frame <= self._delivered:
            return []
        entry = self._frames.setdefault(frame, _Assembly(count, previous))
        entry.chunks[seq] = packet[offset + 20 : offset + 20 + size]
        if flags & _LAST_CHUNK:
            entry.last = seq
            entry.info_size = number  # the last chunk ends with the frame info
        return self._ready()

    def _ready(self) -> list[AvFrame]:
        out: list[AvFrame] = []
        while self._frames:
            oldest = min(self._frames)
            entry = self._frames[oldest]
            in_order = self._delivered is None or entry.previous == self._delivered
            if not (entry.complete and in_order):
                if max(self._frames) - oldest < REORDER_FRAMES:
                    break
                out.append(AvFrame(None))
            if entry.complete:
                first = (entry.last or 0) - entry.count + 1
                data = b"".join(entry.chunks.get((first + i) & 0xFFFF, b"") for i in range(entry.count))
                cut = len(data) - entry.info_size
                out.append(AvFrame(data[:cut], data[cut:]))
            del self._frames[oldest]
            self._delivered = oldest
        return out


@dataclass(slots=True)
class _Command:
    kind: int
    body: bytes
    started: float = 0.0


class AvClient:
    """Client of one video channel; ``frames`` can be read from another thread."""

    def __init__(self, session: IotcSession, channel: int, identity: str, token: str) -> None:
        self._session = session
        self.channel = channel
        self._identity = identity.encode()
        self._token = token.encode()
        self._request = secrets.token_bytes(4)
        self.frames: queue.Queue[AvFrame] = queue.Queue()
        self.muted = False  # the frames are dropped, the channel stays open
        self._overflow = False
        self._assembler = FrameAssembler()
        self._logged_in = asyncio.Event()
        self._packet = 0
        self._acks = 0
        self._last_frame_seq = 0xFFFF
        self._last_command = 0  # of the dashcam
        self._next_command = 0
        self._pending: dict[int, _Command] = {}
        self._timer: asyncio.Task[None] | None = None

    async def start(self, timeout: float) -> None:
        self._session.open_channel(self.channel, self._received)
        login = self._login()
        deadline = time.monotonic() + timeout
        while not self._logged_in.is_set():
            if self._session.closed.is_set():
                raise self._session.close_reason or DashcamError("session closed")
            if time.monotonic() >= deadline:
                raise DashcamError(f"AV channel {self.channel} does not answer")
            self._session.send(self.channel, login)
            try:
                await asyncio.wait_for(self._logged_in.wait(), LOGIN_INTERVAL)
            except TimeoutError:
                continue
        self._timer = asyncio.get_running_loop().create_task(self._resend())

    def ioctrl(self, io_type: int, payload: bytes) -> None:
        """Send a command, again and again until the dashcam has it."""
        self._command(IOCTRL, struct.pack("<I", io_type) + payload)

    async def drain(self, timeout: float) -> None:
        """Wait until the dashcam has received the commands."""
        deadline = time.monotonic() + timeout
        while self._pending and time.monotonic() < deadline:
            if self._session.closed.is_set():
                break
            await asyncio.sleep(0.02)

    def stop(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._session.close_channel(self.channel)

    # -- sending --------------------------------------------------------- #

    def _login(self) -> bytes:
        body = bytearray(570)
        struct.pack_into("<HH", body, 0, LOGIN, _VERSION)
        struct.pack_into("<I", body, 16, 546)
        body[20:24] = self._request
        body[24 : 24 + len(self._identity)] = self._identity
        body[281:313] = hashlib.sha256(self._token).digest()
        struct.pack_into("<II", body, 542, 4, 0x001F07FB)  # what the client supports
        body[560], body[562], body[566] = 3, 1, 1
        return bytes(body)

    def _head(self, kind: int) -> bytes:
        head = struct.pack("<HHI", kind, _VERSION, self._packet)
        self._packet = (self._packet + 1) & 0xFFFF
        return head

    def _command(self, kind: int, body: bytes) -> None:
        number, self._next_command = self._next_command, self._next_command + 1
        command = _Command(kind, body, time.monotonic())
        self._pending[number] = command
        self._send_command(number, command)

    def _send_command(self, number: int, command: _Command) -> None:
        head = self._head(command.kind)
        head += struct.pack("<HHHHHHII", command.kind, number & 0xFFFF, 1, 0, len(command.body), 0, number, 0)
        self._session.send(self.channel, head + command.body)

    def _send_counters(self) -> None:
        seq = self._last_frame_seq
        stamp = int(time.monotonic() * 1000) & 0xFFFFFFFF
        body = struct.pack("<HHHHHHI", seq, seq, self._last_command, 0, 0, self._acks, stamp)
        self._acks = (self._acks + 1) & 0xFFFF
        self._session.send(self.channel, self._head(COUNTERS) + body)

    async def _resend(self) -> None:
        while True:
            await asyncio.sleep(RESEND_INTERVAL)
            now = time.monotonic()
            for number, command in list(self._pending.items()):
                if now - command.started > RESEND_TIME:
                    _LOGGER.debug("Command %d on AV channel %d not acknowledged", number, self.channel)
                    del self._pending[number]
                elif now - command.started >= RESEND_INTERVAL / 2:
                    self._send_command(number, command)

    # -- receiving ------------------------------------------------------- #

    def _received(self, packet: bytes) -> None:
        if len(packet) < 16:
            return
        if packet[0] in _CHUNKS:
            self._on_chunk(packet)
            return
        kind = int.from_bytes(packet[:2], "little")
        if kind == LOGIN_R:
            if packet[20:24] == self._request:
                self._logged_in.set()
        elif kind == COUNTERS:
            done = int.from_bytes(packet[12:14], "little")
            for number in [n for n in self._pending if n <= done]:
                del self._pending[number]
        elif kind in (INTERNAL, IOCTRL) and len(packet) >= 32:
            self._on_command(kind, packet)

    def _on_chunk(self, packet: bytes) -> None:
        offset = 16 if packet[1] & _EXTRA_HEADER else 8
        if len(packet) >= offset + 4:
            self._last_frame_seq = int.from_bytes(packet[offset + 2 : offset + 4], "little")
        if packet[0] == 0x03:
            return  # audio is never asked for
        for frame in self._assembler.feed(packet):
            if self.muted:
                continue
            if self.frames.qsize() >= MAX_QUEUE:
                self._overflow = True
                continue
            if self._overflow:
                self._overflow = False
                self.frames.put(AvFrame(None))
            self.frames.put(frame)

    def _on_command(self, kind: int, packet: bytes) -> None:
        number = int.from_bytes(packet[20:24], "little")
        size = int.from_bytes(packet[16:18], "little")
        body = packet[28 : 28 + size]
        new = number > self._last_command or (number == 0 and self._acks == 0)
        self._last_command = max(self._last_command, number)
        probe = kind == INTERNAL and len(body) >= 12 and body[0] == PROBE
        if probe:
            # The probes are numbered together with the frame chunks.
            self._last_frame_seq = int.from_bytes(body[6:8], "little")
        self._send_counters()
        if not new:
            return
        if probe:
            self._command(INTERNAL, bytes((PROBE_R, 0, 0, 0)) + body[4:12])
        elif kind == IOCTRL:
            _LOGGER.debug(
                "IOCTRL from the dashcam on AV channel %d: type 0x%X, %d bytes %s",
                self.channel,
                int.from_bytes(body[:4], "little"),
                len(body) - 4,
                body[4:36].hex(" "),
            )

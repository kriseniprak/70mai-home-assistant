"""TCP ports of the dashcam through an IOTC session (the SDK's RDT and P2PTunnel).

:class:`Rdt` is a reliable byte stream over one IOTC channel: numbered segments,
cumulative and selective acknowledgements, retransmission. :class:`Tunnel`
multiplexes TCP connections on it, after a login with the token that the 70mai
cloud issues for the dashcam.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import struct

from .iotc import SDK_VERSION, DashcamError, IotcSession

_LOGGER = logging.getLogger(__name__)

# -- RDT --------------------------------------------------------------------- #

_MAGIC = b"\x5a\x97\xc2\xf1"
_SEGMENT = struct.Struct("<4sBBHQBBH")
_RDT_VERSION = 5
SEGMENT_SIZE = 1280

HEARTBEAT, HEARTBEAT_ACK = 0x01, 0x41
DATA, DATA_SACK, DATA_ACK = 0x02, 0x45, 0x46
FIN, FIN_ACK = 0x03, 0x43
QUIT = 0x04
ABORT, ABORT_ACK = 0x20, 0x60

_FIN_SEQ = 0xFFFFFFFFFFFFFFFF
TICK = 0.02
HEARTBEAT_FAST, HEARTBEAT_SLOW = 0.1, 1.0
ACK_DELAY = 0.003
WINDOW = 32
RTO_MIN, RTO_MAX, RTO_START = 0.15, 2.0, 0.4


class _Segment:
    __slots__ = ("attempts", "data", "sent_at")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.attempts = 0
        self.sent_at = 0.0


class Rdt:
    """Reliable stream on a channel; ``on_data`` gets the bytes in order."""

    def __init__(self, session: IotcSession, channel: int, on_data: Callable[[bytes], None], index: int = 1) -> None:
        self._session = session
        self._channel = channel
        self._on_data = on_data
        self._index = index  # how the dashcam addresses us
        self._remote: int | None = None
        self._loop = asyncio.get_running_loop()
        self._open = asyncio.Event()
        self.closed = asyncio.Event()
        # Outgoing
        self._next_seq = 0
        self._waiting: list[bytes] = []
        self._unacked: dict[int, _Segment] = {}
        self._srtt = 0.0
        # Incoming
        self._expected = 0
        self._early: dict[int, bytes] = {}
        self._last_ack = 0.0
        self._ack_timer: asyncio.TimerHandle | None = None
        session.open_channel(channel, self._received)
        self._timer = self._loop.create_task(self._run())

    @property
    def heard(self) -> bool:
        """The dashcam has opened its side of the stream."""
        return self._remote is not None

    def write(self, data: bytes) -> None:
        for start in range(0, len(data), SEGMENT_SIZE):
            self._waiting.append(data[start : start + SEGMENT_SIZE])
        self._flush()

    async def drain(self, timeout: float) -> None:
        """Wait until the dashcam has received everything."""
        deadline = self._loop.time() + timeout
        while (self._waiting or self._unacked) and self._open.is_set() and self._loop.time() < deadline:
            if self.closed.is_set() or self._session.closed.is_set():
                break
            await asyncio.sleep(TICK)

    def close(self) -> None:
        self._timer.cancel()
        if self._ack_timer:
            self._ack_timer.cancel()
        if self._remote is not None and not self.closed.is_set():
            self._send(FIN, _FIN_SEQ, 1)
            for _ in range(2):
                self._send(QUIT)
        self.closed.set()
        self._session.close_channel(self._channel)

    # -- sending --------------------------------------------------------- #

    def _send(self, kind: int, seq: int = 0, attempt: int = 0, payload: bytes = b"", index: int | None = None) -> None:
        target = self._remote or 0 if index is None else index
        head = _SEGMENT.pack(_MAGIC, kind, _RDT_VERSION, len(payload), seq, attempt, target, 0)
        self._session.send(self._channel, head + payload)

    def _flush(self) -> None:
        if not self._open.is_set():
            return
        while self._waiting and len(self._unacked) < WINDOW:
            segment = _Segment(self._waiting.pop(0))
            self._unacked[self._next_seq] = segment
            self._transmit(self._next_seq, segment)
            self._next_seq += 1

    def _transmit(self, seq: int, segment: _Segment) -> None:
        segment.attempts += 1
        segment.sent_at = self._loop.time()
        self._send(DATA, seq, min(segment.attempts, 255), segment.data)

    def _rto(self, attempts: int) -> float:
        base = max(RTO_MIN, self._srtt * 2 + 0.05) if self._srtt else RTO_START
        return min(RTO_MAX, base * 2 ** (attempts - 1))

    async def _run(self) -> None:
        heartbeat = 0.0
        while not self.closed.is_set():
            now = self._loop.time()
            if now >= heartbeat:
                self._send(HEARTBEAT, index=self._index)
                heartbeat = now + (HEARTBEAT_SLOW if self._open.is_set() else HEARTBEAT_FAST)
            for seq, segment in self._unacked.items():
                if now - segment.sent_at >= self._rto(segment.attempts):
                    self._transmit(seq, segment)
            await asyncio.sleep(TICK)

    # -- receiving ------------------------------------------------------- #

    def _received(self, packet: bytes) -> None:
        if len(packet) < _SEGMENT.size or packet[:4] != _MAGIC:
            return
        _, kind, _, size, seq, _, index, _ = _SEGMENT.unpack_from(packet)
        payload = packet[_SEGMENT.size : _SEGMENT.size + size]
        if kind == HEARTBEAT:
            if self._remote is None:
                self._remote = index
            if index == self._remote:
                self._send(HEARTBEAT_ACK)
            return
        if index != self._index or self._remote is None:
            return  # for an older stream
        if kind == HEARTBEAT_ACK:
            if not self._open.is_set():
                self._open.set()
                self._flush()
        elif kind == DATA:
            self._on_segment(seq, payload)
        elif kind == DATA_ACK:
            self._acknowledge(lambda number: number <= seq)
        elif kind == DATA_SACK and len(payload) >= 8:
            count = min(struct.unpack_from("<I", payload, 4)[0], (len(payload) - 8) // 16)
            ranges = [struct.unpack_from("<QQ", payload, 8 + 16 * i) for i in range(count)]
            self._acknowledge(lambda number: any(start <= number <= end for start, end in ranges))
        elif kind in (FIN, QUIT, ABORT):
            if kind != QUIT:
                self._send(FIN_ACK if kind == FIN else ABORT_ACK, seq, 1)
            if not self.closed.is_set():
                _LOGGER.debug("The dashcam closed the tunnel stream (0x%02x)", kind)
                self.closed.set()

    def _acknowledge(self, match: Callable[[int], bool]) -> None:
        now = self._loop.time()
        for seq in [number for number in self._unacked if match(number)]:
            segment = self._unacked.pop(seq)
            if segment.attempts == 1:
                rtt = now - segment.sent_at
                self._srtt = rtt if not self._srtt else 0.875 * self._srtt + 0.125 * rtt
        self._flush()

    def _on_segment(self, seq: int, payload: bytes) -> None:
        if seq > self._expected:
            self._early[seq] = payload
            self._send_sack(seq)
            return
        if seq == self._expected:
            ready = [payload]
            self._expected += 1
            while (later := self._early.pop(self._expected, None)) is not None:
                ready.append(later)
                self._expected += 1
            self._on_data(b"".join(ready))
        self._schedule_ack()

    def _schedule_ack(self) -> None:
        if self._ack_timer is not None or self.closed.is_set():
            return
        wait = self._last_ack + ACK_DELAY - self._loop.time()
        if wait <= 0:
            self._send_ack()
        else:
            self._ack_timer = self._loop.call_later(wait, self._send_ack)

    def _send_ack(self) -> None:
        self._ack_timer = None
        self._last_ack = self._loop.time()
        self._send(DATA_ACK, self._expected - 1, 1)

    def _send_sack(self, seq: int) -> None:
        """Say which segments came after a hole, so that only the hole is sent again."""
        start = end = seq
        while start - 1 in self._early:
            start -= 1
        while end + 1 in self._early:
            end += 1
        payload = struct.pack("<IIQQ", 0, 1, start, end) + bytes(48)
        self._send(DATA_SACK, max(self._expected - 1, 0), 1, payload)


# -- tunnel ------------------------------------------------------------------ #

# Messages: type, connection number, length, body.
_MESSAGE = struct.Struct("<BBH")
CONNECT, PAYLOAD, FINISHED, CLOSED = 1, 2, 3, 4
LOGIN, LOGIN_R = 7, 8
READ_SIZE = 4096
MAX_BACKLOG = 16 * 1024 * 1024
DRAIN_TIMEOUT = 1.5


class Tunnel:
    """Local TCP ports that lead to ports of the dashcam."""

    def __init__(self, session: IotcSession, channel: int) -> None:
        self._session = session
        self._buffer = bytearray()
        self._login: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._servers: list[asyncio.Server] = []
        self._connections: dict[int, asyncio.StreamWriter] = {}
        self._finished: set[int] = set()
        self._last_number = 0
        self.rdt = Rdt(session, channel, self._received)
        self._watch = asyncio.get_running_loop().create_task(self._wait_lost())

    async def login(self, token: str, timeout: float) -> None:
        raw = token.encode()
        try:
            async with asyncio.timeout(timeout):
                self._send(LOGIN, 0, SDK_VERSION + struct.pack("<I", len(raw)) + raw)
                await asyncio.wait((self._login, self._watch), return_when=asyncio.FIRST_COMPLETED)
        except TimeoutError:
            raise DashcamError("the tunnel of the dashcam does not answer") from None
        if not self._login.done():
            raise self._session.close_reason or DashcamError("the dashcam closed the tunnel at the login")
        if status := self._login.result():
            raise DashcamError(f"the dashcam refused the tunnel token ({status})", fatal=True)

    async def map_port(self, remote_port: int) -> int:
        """Listen on a free local port; every connection goes to ``remote_port``."""

        async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await self._serve(remote_port, reader, writer)

        server = await asyncio.start_server(accepted, "127.0.0.1", 0)
        self._servers.append(server)
        return server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Close the connections inside the dashcam, then the tunnel."""
        self._watch.cancel()
        if not self.rdt.closed.is_set():
            for number in self._connections:
                self._send_end(number)
        self._close_local()
        if not self._login.done():
            self._login.cancel()
        await self.rdt.drain(DRAIN_TIMEOUT)
        self.rdt.close()

    def _close_local(self) -> None:
        for server in self._servers:
            server.close()
        self._servers.clear()
        for writer in self._connections.values():
            writer.close()
        self._connections.clear()

    async def _wait_lost(self) -> None:
        """When the dashcam goes away, whoever reads a local port must know."""
        waits = [asyncio.ensure_future(event.wait()) for event in (self.rdt.closed, self._session.closed)]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        self._close_local()

    def _send(self, kind: int, number: int, body: bytes = b"") -> None:
        self.rdt.write(_MESSAGE.pack(kind, number, len(body)) + body)

    def _send_end(self, number: int) -> None:
        if number not in self._finished:
            self._send(FINISHED, number)
        self._send(CLOSED, number, b"\x01")

    async def _serve(self, remote_port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        number = self._last_number
        for _ in range(255):
            number = number % 255 + 1
            if number not in self._connections:
                break
        else:
            writer.close()
            return
        self._last_number = number
        self._connections[number] = writer
        self._finished.discard(number)
        # A sockaddr_in for 127.0.0.1 in the dashcam.
        self._send(CONNECT, number, struct.pack("<H", 2) + struct.pack(">H", remote_port) + b"\x7f\0\0\x01" + bytes(44))
        try:
            while data := await reader.read(READ_SIZE):
                if self._connections.get(number) is not writer:
                    return
                self._send(PAYLOAD, number, data)
        except (ConnectionError, OSError):
            pass
        finally:
            if self._connections.get(number) is writer:
                del self._connections[number]
                if not self.rdt.closed.is_set():
                    self._send_end(number)
            writer.close()

    def _received(self, data: bytes) -> None:
        self._buffer += data
        offset = 0
        while len(self._buffer) - offset >= _MESSAGE.size:
            kind, number, size = _MESSAGE.unpack_from(self._buffer, offset)
            end = offset + _MESSAGE.size + size
            if len(self._buffer) < end:
                break
            self._message(kind, number, bytes(self._buffer[offset + _MESSAGE.size : end]))
            offset = end
        del self._buffer[:offset]

    def _message(self, kind: int, number: int, body: bytes) -> None:
        if kind == LOGIN_R:
            if not self._login.done():
                self._login.set_result(struct.unpack_from("<i", body)[0] if len(body) >= 4 else -1)
            return
        writer = self._connections.get(number)
        if writer is None:
            return
        if kind == PAYLOAD:
            writer.write(body)
            if writer.transport.get_write_buffer_size() > MAX_BACKLOG:
                _LOGGER.warning("The reader of the dashcam stream is too slow: connection closed")
                writer.transport.abort()
        elif kind in (FINISHED, CLOSED):
            # The dashcam closed its side: the local reader sees the end of file.
            if number not in self._finished:
                self._finished.add(number)
                writer.write_eof()
        else:
            _LOGGER.debug("Unknown tunnel message %d (%d bytes)", kind, len(body))

"""IOTC sessions of the ThroughTek Kalay (TUTK) protocol, without the TUTK SDK.

Written from the traffic of the SDK 4.3.8 inside the 70mai app; message names are
those of the SDK log. Everything is UDP and every packet is obfuscated (not
encrypted) by :func:`scramble`.

1. ``QUERY_DEVICE5`` to the master server of the region and of the 70mai realm:
   it returns the two P2P servers the dashcam is registered on.
2. ``HELLO`` to both: our public address, hence whether our NAT keeps the port.
3. ``PRECHECK2``: answered when the dashcam is online.
4. ``P2P_REQUEST``: the server introduces the two sides (``PUNCH_TO``), which then
   ``KNOCK`` on each other's addresses. ``RLY_REQUEST`` meanwhile prepares a relay.
5. Data packets carry a channel number (0-31) and the 8 random bytes that
   identify the session. The relay is used until a direct path answers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
import logging
import secrets
import socket
import struct
import time

_LOGGER = logging.getLogger(__name__)

# The part of the 70mai TUTK license that the network sees (it is in the name of
# the master server).
REALM = "188cdkk4ctn75xv5put9"
AUTH_KEY = b"00000000"
MASTER_PORT = 10240
SDK_VERSION = bytes((2, 8, 3, 4))  # 4.3.8.2
PROTOCOL = 0x1D

# Message types
QUERY_DEVICE, QUERY_DEVICE_R = 0x1007, 0x1008
HELLO, HELLO_R = 0x8003, 0x8004
PRECHECK, PRECHECK_R = 0x0214, 0x0216
P2P_REQUEST, PUNCH_TO = 0x0203, 0x0301
KNOCK, KNOCK_R, KNOCK_PORT, KNOCK_RR, KNOCK_PORT_R = 0x0401, 0x0402, 0x0403, 0x0404, 0x0405
P2P_DATA_OUT, P2P_DATA_IN = 0x0407, 0x0408
P2P_CLOSE_OUT, P2P_CLOSE_IN = 0x0417, 0x0418
P2P_ALIVE, P2P_ALIVE_R = 0x0427, 0x0428
RLY_REQUEST, RLY_REQUEST_R = 0x020A, 0x020B
RLY_INFO_REQUEST, RLY_INFO, RLY_INFO_R = 0x0209, 0x0303, 0x030C
RLY_DATA_OUT, RLY_DATA_IN = 0x0504, 0x0503
RLY_CLOSE_OUT, RLY_CLOSE_IN = 0x0514, 0x0513
RLY_ALIVE = 0x0524

NAT_CONE, NAT_SYMMETRIC = 2, 3
RELAY_TIMEOUT = 60  # seconds the server keeps the relay request
RELAY_REFUSED = -1

TICK = 0.1
ALIVE_INTERVAL = 2
ALIVE_TIMEOUT = 30
CLOSE_PACKETS = 3  # one may get lost: the dashcam would keep the session open
CLOSE_INTERVAL = 0.03
# Time left to a direct path before the relay is used, once the relay is ready.
DIRECT_GRACE = 0.2
# On the relay, keep trying a direct path this long.
KNOCK_INTERVAL = 0.1
KNOCK_TIME = 10
# How far from the recent ports of the dashcam's NAT to look for the one it uses with us.
PORT_STEPS = 32

Address = tuple[str, int]

_HEADER = struct.Struct("<BBBBHHHHHBB")


class DashcamError(Exception):
    """The connection to the dashcam failed or ended."""

    def __init__(self, message: str, *, fatal: bool = False, offline: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal  # a new attempt cannot help
        self.offline = offline


# -- obfuscation ------------------------------------------------------------- #

_KEY = b"Charlie is the designer of P2P!!"
# Byte swaps by block size; each one is its own inverse.
_SWAP16 = (11, 9, 8, 15, 13, 10, 12, 14, 2, 1, 5, 0, 6, 4, 7, 3)
_SWAPS = {2: (1, 0), 4: (2, 3, 0, 1), 8: (7, 4, 3, 2, 1, 6, 5, 0)}
_PARTIAL = 64  # bytes obfuscated when bit 0 of the fourth header byte is set


@lru_cache(maxsize=128)
def _rotation(blocks: int, shifts: tuple[int, ...]) -> tuple[tuple[int, int, int, int], ...]:
    """Masks that rotate left the four 32-bit words of every 16-byte block."""
    every = sum(1 << (128 * i) for i in range(blocks))
    plan = []
    for word, shift in enumerate(shifts):
        low = ((1 << shift) - 1) << (32 * word)
        keep = ((1 << (32 - shift)) - 1) << (32 * word)
        plan.append((shift, keep * every, 32 - shift, low * every))
    return tuple(plan)


def _rotate(data: bytes, shifts: tuple[int, ...]) -> bytes:
    value = int.from_bytes(data, "little")
    out = 0
    for left, keep, right, low in _rotation(len(data) // 16, shifts):
        out |= ((value & keep) << left) | ((value >> right) & low)
    return out.to_bytes(len(data), "little")


def _permute(data: bytes, order: tuple[int, ...]) -> bytes:
    size = len(order)
    out = bytearray(len(data))
    for target, source in enumerate(order):
        out[target::size] = data[source::size]
    return bytes(out)


def _xor(data: bytes, key: bytes) -> bytes:
    size = len(data)
    key = (key * (size // len(key) + 1))[:size]
    return (int.from_bytes(data, "little") ^ int.from_bytes(key, "little")).to_bytes(size, "little")


def _swap_tail(data: bytes) -> bytes:
    order = _SWAPS.get(len(data))
    return _permute(data, order) if order else data


def _unscramble(data: bytes) -> bytes:
    whole = len(data) & ~15
    out = b""
    if whole:
        out = _permute(_rotate(data[:whole], (3, 7, 11, 15)), _SWAP16)
        out = _rotate(_xor(out, _KEY[:16]), (1, 5, 9, 13))
    tail = data[whole:]
    return out + _xor(_swap_tail(tail), _KEY) if tail else out


def _scramble(data: bytes) -> bytes:
    whole = len(data) & ~15
    out = b""
    if whole:
        out = _xor(_rotate(data[:whole], (31, 27, 23, 19)), _KEY[:16])
        out = _rotate(_permute(out, _SWAP16), (29, 25, 21, 17))
    tail = data[whole:]
    return out + _swap_tail(_xor(tail, _KEY)) if tail else out


def scramble(packet: bytes) -> bytes:
    """Obfuscate a packet the way the SDK does."""
    if packet[3] & 1 and len(packet) > _PARTIAL:
        return _scramble(packet[:_PARTIAL]) + packet[_PARTIAL:]
    return _scramble(packet)


def unscramble(packet: bytes) -> bytes:
    """Undo :func:`scramble`."""
    clear = _unscramble(packet)
    if clear[3] & 1 and len(packet) > _PARTIAL:
        return clear[:_PARTIAL] + packet[_PARTIAL:]
    return clear


# -- packets ----------------------------------------------------------------- #


@dataclass(slots=True)
class Header:
    kind: int
    seq: int
    session: int
    channel: int


def build(kind: int, flags: int, body: bytes, *, stage: int = 2, seq: int = 0, session: int = 0, ch: int = 0) -> bytes:
    """A clear packet: 16-byte header and body."""
    return _HEADER.pack(4, 2, PROTOCOL, stage, len(body), seq, kind, flags, session, ch, 0) + body


def parse(packet: bytes) -> tuple[Header, bytes] | None:
    if len(packet) < 16:
        return None
    version, sub, _, _, size, seq, kind, _, session, channel, _ = _HEADER.unpack_from(packet)
    if version != 4 or sub != 2 or len(packet) < 16 + size:
        return None
    return Header(kind, seq, session, channel), packet[16 : 16 + size]


def pack_address(address: Address, family: int = 2) -> bytes:
    return struct.pack("<H", family) + struct.pack(">H", address[1]) + socket.inet_aton(address[0]) + bytes(8)


def unpack_address(data: bytes) -> Address | None:
    port, ip = struct.unpack_from(">H4s", data, 2)
    return (socket.inet_ntoa(ip), port) if port and any(ip) else None


def master_host(region: str | None, realm: str = REALM) -> str:
    """Name of the server that knows where the dashcam is registered."""
    region = (region or "eu").lower()
    return f"{region}-c-master-{realm}.{'kalay.net.cn' if region == 'cn' else 'iotcplatform.com'}"


# -- session ----------------------------------------------------------------- #


@dataclass
class _Server:
    """What we know from one of the two P2P servers."""

    address: Address
    seen_as: Address | None = None
    online: bool = False
    punched: bool = False
    relay: int | None = None  # last answer to RLY_REQUEST (0: ready)


@dataclass
class _Peer:
    """Addresses of the dashcam to knock on."""

    known: set[Address] = field(default_factory=set)
    recent: set[Address] = field(default_factory=set)  # ports its NAT gave it for other peers
    tried: set[Address] = field(default_factory=set)
    step: int = 0


ChannelHandler = Callable[[bytes], None]


class IotcSession(asyncio.DatagramProtocol):
    """One session with a dashcam. Use it only from its event loop."""

    def __init__(self, uid: str, region: str | None, *, realm: str = REALM) -> None:
        self.uid = uid.encode()
        if len(self.uid) != 20:
            raise DashcamError("invalid dashcam UID", fatal=True)
        self.region = region
        self.realm = realm
        self.random_id = secrets.token_bytes(8)
        self.closed = asyncio.Event()
        self.close_reason: DashcamError | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._local: list[Address] = []
        self._masters: list[Address] = []
        self._servers: dict[Address, _Server] = {}
        self._peer = _Peer()
        self._instance = secrets.randbelow(0xFFFF)
        self._hello = 0
        self._direct: Address | None = None
        self._relay: tuple[Address, int] | None = None
        self._relay_server: Address | None = None
        self._relay_since = 0.0
        self._changed = asyncio.Event()
        self._channels: dict[int, ChannelHandler] = {}
        self._seq: dict[int, int] = {}
        self._last_packet = time.monotonic()
        self._alive: asyncio.Task[None] | None = None

    # -- public ---------------------------------------------------------- #

    @property
    def mode(self) -> str | None:
        """``lan``, ``p2p`` or ``relay``."""
        if self._direct:
            return "lan" if _is_private(self._direct[0]) else "p2p"
        return "relay" if self._relay else None

    async def connect(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        host = master_host(self.region, self.realm)
        try:
            found = await loop.getaddrinfo(host, MASTER_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM)
        except OSError as err:
            raise DashcamError(f"cannot resolve {host} ({err})") from err
        self._masters = list(dict.fromkeys(info[4][:2] for info in found))
        self._transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", 0))
        sock = self._transport.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        self._local = [(_local_ip(self._masters[0]), sock.getsockname()[1])]
        while not self._ready(loop.time()):
            if loop.time() >= deadline:
                raise self._failure()
            if self.closed.is_set():
                raise self.close_reason or DashcamError("session closed")
            self._advance()
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), TICK)
            except TimeoutError:
                continue
        _LOGGER.debug("IOTC session open (%s)", self.mode)
        self._alive = loop.create_task(self._keep_alive())

    def open_channel(self, channel: int, handler: ChannelHandler) -> None:
        self._channels[channel] = handler
        self._seq.setdefault(channel, 0)

    def close_channel(self, channel: int) -> None:
        self._channels.pop(channel, None)

    def send(self, channel: int, payload: bytes) -> None:
        """Send one datagram on a channel (no guarantee of delivery)."""
        seq = self._seq.get(channel, 0)
        self._seq[channel] = (seq + 1) & 0xFFFF
        body = struct.pack("<I", 12) + self.random_id + payload
        if self._direct:
            session = int.from_bytes(self.random_id[:2], "little")
            packet = build(P2P_DATA_OUT, 0x21, body, stage=10, seq=seq, session=session, ch=channel)
            self._send(packet, self._direct)
        elif self._relay:
            address, session = self._relay
            self._send(build(RLY_DATA_OUT, 0x24, body, stage=10, seq=seq, session=session, ch=channel), address)

    async def close(self) -> None:
        """Tell the dashcam and free the socket."""
        if self._alive:
            self._alive.cancel()
            self._alive = None
        if self._transport is None:
            return
        self.end(None)
        for _ in range(CLOSE_PACKETS):
            if self._direct:
                self._send(build(P2P_CLOSE_OUT, 0x21, self.random_id, stage=10), self._direct)
            if self._relay:
                address, session = self._relay
                self._send(build(RLY_CLOSE_OUT, 0x24, self.random_id, stage=10, session=session), address)
            await asyncio.sleep(CLOSE_INTERVAL)
        self._transport.close()
        self._transport = None

    # -- rendezvous ------------------------------------------------------ #

    def _ready(self, now: float) -> bool:
        if self._direct:
            return True
        return self._relay is not None and now - self._relay_since >= DIRECT_GRACE

    def _failure(self) -> DashcamError:
        if not self._servers:
            return DashcamError("no answer from the TUTK master server")
        if not any(server.seen_as for server in self._servers.values()):
            return DashcamError("no answer from the TUTK P2P servers")
        if not any(server.online for server in self._servers.values()):
            return DashcamError("the dashcam is not connected to the TUTK servers", offline=True)
        if any(server.relay == RELAY_REFUSED for server in self._servers.values()):
            return DashcamError("the dashcam refuses the connection")
        return DashcamError("the dashcam does not answer")

    def _advance(self) -> None:
        """(Re)send what the current stage needs."""
        if not self._servers:
            body = self.uid + self.realm[:16].encode() + struct.pack("<H", 6)
            for master in self._masters:
                self._send(build(QUERY_DEVICE, 0x18, body), master)
            return
        for server in self._servers.values():
            if server.seen_as is None:
                body = struct.pack("<IHH", self._hello, self._instance, 0)
                self._hello += 1
                self._send(build(HELLO, 0x3F, body), server.address)
            elif not server.online:
                self._send(build(PRECHECK, 0x24, self.uid + bytes(4) + AUTH_KEY), server.address)
            else:
                if not server.punched:
                    self._send(build(P2P_REQUEST, 0x34, self._p2p_request()), server.address)
                if self._relay is None and server.relay != 0:
                    body = self.uid + self.random_id + struct.pack("<III", RELAY_TIMEOUT, 0, 0) + AUTH_KEY
                    self._send(build(RLY_REQUEST, 0x24, body), server.address)
        if self._relay is None and self._relay_server:
            self._request_relay_info(self._relay_server, True)
        self._knock()

    def _p2p_request(self) -> bytes:
        body = bytearray(272)
        body[0:20] = self.uid
        for i, address in enumerate(self._local[:4]):
            body[20 + 16 * i : 36 + 16 * i] = pack_address(address, family=0)
        body[84:92] = self.random_id
        struct.pack_into("<I", body, 92, self._nat_type())
        body[256:264] = AUTH_KEY
        return bytes(body)

    def _nat_type(self) -> int:
        """Two servers that see us on the same port: the dashcam will too."""
        seen = {server.seen_as for server in self._servers.values() if server.seen_as}
        return NAT_SYMMETRIC if len(seen) > 1 else NAT_CONE

    def _knock_body(self, port_answer: bool = False) -> bytes:
        return self.uid + self.random_id + struct.pack("<I", port_answer) + SDK_VERSION

    def _knock(self) -> None:
        body = self._knock_body()
        for address in self._peer.known:
            self._send(build(KNOCK, 0x33, body), address)
        for address in self._next_guesses():
            self._send(build(KNOCK_PORT, 0x33, body), address)

    def _next_guesses(self) -> set[Address]:
        """Ports to try now on a dashcam whose NAT uses another one for each peer.

        Mobile operators give a subscriber a small block of ports, so the one for
        us is near the recent ones: look a step further from them every time.
        """
        peer = self._peer
        if peer.step > PORT_STEPS:  # the dashcam may have opened its port meanwhile
            peer.step = 0
            peer.tried.clear()
        ports = {(ip, port + sign * peer.step) for ip, port in peer.recent for sign in (1, -1)}
        ports = {address for address in ports - peer.tried - peer.known if 1024 <= address[1] <= 65535}
        peer.tried |= ports
        peer.step += 1
        return ports

    def _request_relay_info(self, server: Address, wanted: bool) -> None:
        body = self.uid + self.random_id + struct.pack("<I", wanted) + SDK_VERSION
        body += struct.pack("<II", PROTOCOL, self._nat_type())
        self._send(build(RLY_INFO_REQUEST, 0x24, body), server)

    async def _keep_alive(self) -> None:
        loop = asyncio.get_running_loop()
        knock_until = loop.time() + KNOCK_TIME
        while True:
            if self._direct:
                self._send(build(P2P_ALIVE, 0x21, self.random_id, stage=10), self._direct)
            elif self._relay:
                address, session = self._relay
                self._send(build(RLY_ALIVE, 0x24, self.random_id, stage=10, session=session), address)
            next_alive = loop.time() + ALIVE_INTERVAL
            while self._direct is None and loop.time() < min(next_alive, knock_until):
                self._knock()
                await asyncio.sleep(KNOCK_INTERVAL)
            await asyncio.sleep(max(0, next_alive - loop.time()))
            if time.monotonic() - self._last_packet > ALIVE_TIMEOUT:
                self.end(DashcamError(f"no packets from the dashcam for {ALIVE_TIMEOUT} s"))
                return

    def end(self, reason: DashcamError | None) -> None:
        """Mark the session as ended; :meth:`close` still has to be called."""
        if not self.closed.is_set():
            self.close_reason = reason
            self.closed.set()
            self._changed.set()

    # -- datagrams ------------------------------------------------------- #

    def _send(self, packet: bytes, address: Address) -> None:
        if self._transport is not None:
            self._transport.sendto(scramble(packet), address)

    def error_received(self, exc: Exception) -> None:
        # ICMP errors from the addresses we try are expected.
        _LOGGER.debug("UDP error: %s", exc)

    def datagram_received(self, data: bytes, addr: Address) -> None:
        parsed = parse(unscramble(data)) if len(data) >= 16 else None
        if parsed is None:
            return
        header, body = parsed
        if header.kind in (P2P_DATA_IN, RLY_DATA_IN):
            if len(body) >= 12 and body[4:12] == self.random_id:
                self._last_packet = time.monotonic()
                if handler := self._channels.get(header.channel):
                    handler(body[12:])
            return
        self._control(header, body, addr)

    def _control(self, header: Header, body: bytes, addr: Address) -> None:
        kind = header.kind
        server = self._servers.get(addr)
        if kind in (P2P_ALIVE_R, P2P_CLOSE_IN, RLY_CLOSE_IN):
            if body[:8] != self.random_id:
                return
            self._last_packet = time.monotonic()
            # After the switch to the direct path the relay is closed: not the session.
            if kind == P2P_CLOSE_IN or (kind == RLY_CLOSE_IN and not self._direct):
                self.end(DashcamError("the dashcam closed the session"))
        elif kind == QUERY_DEVICE_R and addr in self._masters:
            self._on_device_info(body)
        elif kind == HELLO_R and server and len(body) >= 16:
            server.seen_as = unpack_address(body)
            self._changed.set()
        elif body[:20] != self.uid:
            return
        elif kind == PRECHECK_R and server:
            server.online = True
            self._changed.set()
        elif kind == PUNCH_TO and server and len(body) >= 260:
            self._on_punch(server, body)
        elif kind == RLY_REQUEST_R and server and body[24:32] == self.random_id:
            self._on_relay_answer(server, struct.unpack_from("<i", body, 20)[0])
        elif kind == RLY_INFO and server and body[56:64] == self.random_id:
            session = struct.unpack_from("<I", body, 20)[0]
            packet = build(RLY_INFO_R, 0x24, self.uid + self.random_id, session=session & 0xFFFF)
            self._send(packet, addr)
            if self._relay is None:
                self._relay = (addr, session & 0xFFFF)
                self._relay_since = asyncio.get_running_loop().time()
                self._changed.set()
        elif kind in (KNOCK, KNOCK_PORT, KNOCK_R, KNOCK_RR, KNOCK_PORT_R) and body[20:28] == self.random_id:
            self._on_knock(kind, addr)

    def _on_device_info(self, body: bytes) -> None:
        if self._servers or body[:20] != self.uid or len(body) < 56:
            return
        offset = 56
        while offset + 4 <= len(body):
            unit, size = struct.unpack_from("<HH", body, offset)
            data = body[offset + 4 : offset + 4 + size]
            if unit == 2:  # list of P2P servers
                for i in range(0, len(data) - 15, 16):
                    if address := unpack_address(data[i : i + 16]):
                        self._servers[address] = _Server(address)
            offset += 4 + size
        if self._servers:
            self._changed.set()

    def _on_punch(self, server: _Server, body: bytes) -> None:
        first = not server.punched
        server.punched = True
        wan = unpack_address(body[20:36])
        if wan:
            self._peer.known.add(wan)
        for i in range(4):
            if lan := unpack_address(body[36 + 16 * i : 52 + 16 * i]):
                self._peer.known.add(lan)
        for i in range(8):  # ports its NAT used recently
            if recent := unpack_address(body[116 + 16 * i : 132 + 16 * i]):
                self._peer.recent.add(recent)
        if wan and struct.unpack_from("<I", body, 112)[0] >= NAT_SYMMETRIC:
            self._peer.recent.add(wan)
        if first and not self._direct:
            self._knock()

    def _on_relay_answer(self, server: _Server, result: int) -> None:
        server.relay = result
        if result != 0:
            return  # -7: request received, the dashcam has not answered yet
        if self._relay_server is None:
            self._relay_server = server.address
            self._request_relay_info(server.address, True)
        elif self._relay_server != server.address:
            self._request_relay_info(server.address, False)

    def _on_knock(self, kind: int, addr: Address) -> None:
        self._last_packet = time.monotonic()
        if kind in (KNOCK, KNOCK_PORT):
            # Our answer opens the way back; the dashcam confirms with KNOCK_RR.
            answer = KNOCK_R if kind == KNOCK else KNOCK_PORT_R
            self._send(build(answer, 0x33, self._knock_body(kind == KNOCK_PORT)), addr)
            return
        if kind in (KNOCK_R, KNOCK_PORT_R):
            self._send(build(KNOCK_RR, 0x33, self._knock_body()), addr)
        if self._direct is None:
            self._direct = addr
            _LOGGER.debug("Direct path to the dashcam open")
            self._changed.set()


def _local_ip(target: Address) -> str:
    """Address of this host on the route to ``target`` (nothing is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(target)
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def _is_private(ip: str) -> bool:
    first, second = (int(part) for part in ip.split(".")[:2])
    return first == 10 or (first, second) == (192, 168) or (first == 172 and 16 <= second < 32)

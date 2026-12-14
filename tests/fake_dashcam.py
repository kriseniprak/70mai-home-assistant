"""A dashcam and its TUTK servers on localhost, for the tests of the direct connection.

It speaks the device side of the protocol recorded from a 70mai T800: master and
P2P server, direct or relayed session, tunnel to a local TCP port, AV channels.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import struct
from typing import Any

from custom_components.seventymai.p2p import av, iotc
from custom_components.seventymai.p2p.tunnel import Rdt

UID = "TESTUID0000000000001"
TOKEN = "tunnel-token"
RELAY_SESSION = 0x13


class _Endpoint(asyncio.DatagramProtocol):
    def __init__(self, handler) -> None:
        self.handler = handler
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        header, body = iotc.parse(iotc.unscramble(data))
        self.handler(header, body, addr)

    def send(self, packet: bytes, addr: tuple[str, int]) -> None:
        self.transport.sendto(iotc.scramble(packet), addr)

    @property
    def address(self) -> tuple[str, int]:
        return self.transport.get_extra_info("sockname")


class FakeDashcam:
    """``direct=False``: only the relay works. ``loss``: share of the data packets lost.

    ``port_shift``: the servers see the dashcam on ports this far from the one that
    it uses with us (symmetric NAT).
    """

    def __init__(
        self, tcp_port: int = 0, *, online: bool = True, direct: bool = True, loss: float = 0, port_shift: int = 0
    ) -> None:
        self.tcp_port = tcp_port
        self.online = online
        self.direct = direct
        self.loss = loss
        self.port_shift = port_shift
        self.random = random.Random(70)
        self.kinds: list[int] = []
        self.ports: list[int] = []
        self.modes = 0
        self.closed = 0
        self.login_status = 0
        self.video: list[tuple[bytes, bytes]] = []
        self.ioctrls: list[tuple[int, int, bytes]] = []
        self._client: tuple[str, int] | None = None
        self._random_id = b""
        self._relayed = False
        self._channels: dict[int, Any] = {}
        self._seq: dict[int, int] = {}
        self._rdt: Rdt | None = None
        self._buffer = b""
        self._tcp: dict[int, asyncio.StreamWriter] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._av_seen: set[tuple[int, int]] = set()
        self._av_packet = 0

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.server = _Endpoint(self._on_server)
        self.device = _Endpoint(self._on_device)
        for endpoint in (self.server, self.device):
            await loop.create_datagram_endpoint(lambda endpoint=endpoint: endpoint, local_addr=("127.0.0.1", 0))

    async def stop(self) -> None:
        if self._rdt:
            self._rdt.close()
        for task in self._tasks:
            task.cancel()
        for writer in self._tcp.values():
            writer.close()
        self.server.transport.close()
        self.device.transport.close()

    # -- TUTK servers ---------------------------------------------------- #

    def _on_server(self, header: iotc.Header, body: bytes, addr: tuple[str, int]) -> None:
        kind = header.kind
        self.kinds.append(kind)
        uid, seen_as = UID.encode(), iotc.pack_address(addr)

        def reply(answer: int, data: bytes, **kw: Any) -> None:
            self.server.send(iotc.build(answer, 0x42, data, **kw), addr)

        if kind == iotc.QUERY_DEVICE:
            assert body == uid + iotc.REALM[:16].encode() + b"\x06\x00"
            servers = iotc.pack_address(self.server.address)
            units = struct.pack("<HH", 2, len(servers)) + servers + struct.pack("<HHI", 3, 4, 0x30)
            reply(iotc.QUERY_DEVICE_R, uid + bytes(16) + seen_as + struct.pack("<HH", 5, 2) + units)
        elif kind == iotc.HELLO:
            reply(iotc.HELLO_R, seen_as + body)
        elif kind == iotc.PRECHECK and self.online:
            reply(iotc.PRECHECK_R, uid + bytes(28))
        elif kind == iotc.P2P_REQUEST:
            assert len(body) == 272 and body[256:264] == iotc.AUTH_KEY
            self._start_session(body[84:92])
            if self.direct:
                ip, port = self.device.address
                seen = iotc.pack_address((ip, port + self.port_shift))
                recent = iotc.pack_address((ip, port + 2 * self.port_shift)) if self.port_shift else bytes(16)
                nat = struct.pack("<II", 2, 3 if self.port_shift else 2)
                reply(iotc.PUNCH_TO, uid + seen + bytes(64) + body[84:92] + nat + recent + bytes(160))
        elif kind == iotc.RLY_REQUEST:
            self._start_session(body[20:28])
            first = self.kinds.count(kind) == 1
            reply(iotc.RLY_REQUEST_R, uid + struct.pack("<i", -7 if first else 0) + body[20:28])
        elif kind == iotc.RLY_INFO_REQUEST and struct.unpack_from("<I", body, 28)[0]:
            info = struct.pack("<I", RELAY_SESSION) + seen_as + iotc.pack_address(self.device.address)
            reply(iotc.RLY_INFO, uid + info + body[20:28] + bytes(24))
        elif kind == iotc.RLY_DATA_OUT:
            assert header.session == RELAY_SESSION
            if self._client is None:
                self._client, self._relayed = addr, True
            self._on_data(header, body)
        elif kind == iotc.RLY_CLOSE_OUT:
            self.closed += 1

    # -- dashcam --------------------------------------------------------- #

    def _start_session(self, random_id: bytes) -> None:
        if random_id != self._random_id:
            self._random_id = random_id
            self._client = None

    def _on_device(self, header: iotc.Header, body: bytes, addr: tuple[str, int]) -> None:
        kind = header.kind
        self.kinds.append(kind)
        if kind == iotc.KNOCK:
            self.device.send(iotc.build(iotc.KNOCK_R, 0x33, body), addr)
        elif kind == iotc.KNOCK_PORT:
            self.device.send(iotc.build(iotc.KNOCK_PORT_R, 0x33, body), addr)
        elif kind == iotc.KNOCK_RR:
            self._client, self._relayed = addr, False
        elif kind == iotc.P2P_DATA_OUT:
            self._on_data(header, body)
        elif kind == iotc.P2P_ALIVE:
            self.device.send(iotc.build(iotc.P2P_ALIVE_R, 0x12, body, stage=10), addr)
        elif kind == iotc.P2P_CLOSE_OUT:
            self.closed += 1

    def close_session(self) -> None:
        self.device.send(iotc.build(iotc.P2P_CLOSE_IN, 0x12, self._random_id, stage=10), self._client)

    def _on_data(self, header: iotc.Header, body: bytes) -> None:
        assert body[4:12] == self._random_id
        if self.random.random() < self.loss:
            return
        payload = body[12:]
        if header.channel == 1:
            assert payload == b"tunnelav"
            self.modes += 1
            if self._rdt is None:
                self._rdt = Rdt(self, 2, self._on_tunnel, index=6)
        elif handler := self._channels.get(header.channel):
            handler(payload)
        elif header.channel >= 3:
            self._on_av(header.channel, payload)

    # The part of IotcSession that Rdt needs.

    def open_channel(self, channel: int, handler: Any) -> None:
        self._channels[channel] = handler

    def close_channel(self, channel: int) -> None:
        self._channels.pop(channel, None)

    def send(self, channel: int, payload: bytes) -> None:
        if self.random.random() < self.loss or self._client is None:
            return
        seq = self._seq[channel] = self._seq.get(channel, -1) + 1
        body = struct.pack("<I", 12) + self._random_id + payload
        if self._relayed:
            self.server.send(iotc.build(iotc.RLY_DATA_IN, 0x42, body, stage=10, seq=seq, ch=channel), self._client)
        else:
            self.device.send(iotc.build(iotc.P2P_DATA_IN, 0x12, body, stage=10, seq=seq, ch=channel), self._client)

    # -- tunnel ---------------------------------------------------------- #

    def _on_tunnel(self, data: bytes) -> None:
        self._buffer += data
        while len(self._buffer) >= 4:
            kind, number, size = struct.unpack_from("<BBH", self._buffer)
            if len(self._buffer) < 4 + size:
                return
            body, self._buffer = self._buffer[4 : 4 + size], self._buffer[4 + size :]
            if kind == 7:
                assert body == iotc.SDK_VERSION + struct.pack("<I", len(TOKEN)) + TOKEN.encode()
                self._rdt.write(struct.pack("<BBHii", 8, 0, 8, self.login_status, 0))
            elif kind == 1:
                assert len(body) == 52 and body[4:8] == b"\x7f\0\0\x01"
                self.ports.append(struct.unpack_from(">H", body, 2)[0])
                self._tcp[number] = asyncio.Queue()
                task = asyncio.get_running_loop().create_task(self._tcp_client(number, self._tcp[number]))
                self._tasks.add(task)
            elif kind == 2:
                self._tcp[number].put_nowait(body)
            elif kind == 3:
                self._tcp[number].put_nowait(None)

    async def _tcp_client(self, number: int, outgoing: asyncio.Queue) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.tcp_port)
        self._tcp[number] = _QueueWriter(outgoing, writer)

        async def pump() -> None:
            while (data := await outgoing.get()) is not None:
                writer.write(data)
            writer.write_eof()

        pumping = asyncio.get_running_loop().create_task(pump())
        self._tasks.add(pumping)
        while data := await reader.read(3000):
            self._rdt.write(struct.pack("<BBH", 2, number, len(data)) + data)
        self._rdt.write(struct.pack("<BBH", 3, number, 0))
        pumping.cancel()
        writer.close()

    # -- video ----------------------------------------------------------- #

    def _av_head(self, kind: int) -> bytes:
        head = struct.pack("<HHI", kind, 0x0B, self._av_packet)
        self._av_packet += 1
        return head

    def _on_av(self, channel: int, packet: bytes) -> None:
        kind = int.from_bytes(packet[:2], "little")
        if kind == av.LOGIN:
            assert len(packet) == 570 and packet[24:30] == b"terry\0"
            assert packet[281:313] == hashlib.sha256(b"xiaoming").digest()
            self.send(channel, struct.pack("<HHI", av.LOGIN_R, 0x0B, 0) + bytes(12) + packet[20:24] + bytes(36))
        elif kind == av.IOCTRL:
            number, size = struct.unpack_from("<I", packet, 20)[0], struct.unpack_from("<H", packet, 16)[0]
            io_type, payload = struct.unpack_from("<I", packet, 28)[0], packet[32 : 28 + size]
            self.send(channel, self._av_head(av.COUNTERS) + struct.pack("<HHHHHHI", 0xFFFF, 0xFFFF, number, 0, 0, 0, 0))
            if (channel, number) in self._av_seen:
                return
            self._av_seen.add((channel, number))
            self.ioctrls.append((channel, io_type, payload))
            if io_type == 0x1FF:
                for frame, (data, info) in enumerate(self.video, 1):
                    for chunk in chunks(frame, data, info, seq=2 + 100 * frame):
                        self.send(channel, chunk)


class _QueueWriter:
    """What the tunnel needs once a TCP connection is open."""

    def __init__(self, outgoing: asyncio.Queue, writer: asyncio.StreamWriter) -> None:
        self.put_nowait = outgoing.put_nowait
        self.close = writer.close


def chunks(frame: int, data: bytes, info: bytes, *, seq: int, size: int = 1024) -> list[bytes]:
    """The packets of one frame: the last chunk also carries the frame info."""
    kind = 5 if info[2] else 7
    whole = data + info
    parts = [whole[i : i + size] for i in range(0, len(whole), size)]
    packets = []
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        flags = (1 if last else 0) | (8 if i == 0 and not last else 0)
        extra = bytes(8) if flags & 8 else b""
        number = len(info) if last else i
        chunk = (seq + i) & 0xFFFF
        head = struct.pack("<BBHI", kind, flags, 0x0B, chunk) + extra
        head += struct.pack("<BBHHHHHII", kind, flags & 1, chunk, len(parts), number, len(part), 0, frame - 1, frame)
        packets.append(head + part)
    return packets

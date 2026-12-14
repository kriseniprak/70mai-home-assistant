"""The TUTK protocol, against a fake dashcam on localhost."""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest

from custom_components.seventymai.p2p import dashcam as dashcam_module, iotc
from custom_components.seventymai.p2p.av import AvClient, FrameAssembler
from custom_components.seventymai.p2p.dashcam import DashcamConnection
from custom_components.seventymai.p2p.iotc import DashcamError, IotcSession
from custom_components.seventymai.p2p.tunnel import Tunnel

from .fake_dashcam import TOKEN, UID, FakeDashcam, chunks

KEY_INFO = bytes.fromhex("4e00010000000000a3000000bd2b2201")
DELTA_INFO = bytes.fromhex("4e00000000000000a40000000d2c2201")


@pytest.fixture
async def camera(monkeypatch, socket_enabled):
    """Start fake dashcams; the client finds the last one instead of the real servers."""
    started: list[FakeDashcam] = []

    async def start(**options) -> FakeDashcam:
        fake = FakeDashcam(**options)
        await fake.start()
        started.append(fake)
        monkeypatch.setattr(iotc, "master_host", lambda region, realm: "127.0.0.1")
        monkeypatch.setattr(iotc, "MASTER_PORT", fake.server.address[1])
        return fake

    yield start
    for fake in started:
        await fake.stop()


@pytest.fixture
async def echo_server(socket_enabled):
    """A TCP server that answers one line with as many bytes as asked."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        size = int(await reader.readline())
        writer.write(bytes(i * 7 % 251 for i in range(size)))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


# -- packets --------------------------------------------------------------- #


def test_packet_bytes() -> None:
    """A knock exactly as the SDK sends it (made-up UID and session)."""
    clear = iotc.build(iotc.KNOCK, 0x33, UID.encode() + bytes(range(8)) + bytes(4) + iotc.SDK_VERSION)
    assert clear.hex() == (
        "04021d02240000000104330000000000544553545549443030303030303030303030303100010203040506070000000002080304"
    )
    header, body = iotc.parse(clear)
    assert header.kind == iotc.KNOCK and body[:20] == UID.encode()


@pytest.mark.parametrize("size", [16, 18, 20, 24, 27, 64, 80, 1088])
@pytest.mark.parametrize("stage", [2, 10, 11])
def test_scramble_round_trip(size: int, stage: int) -> None:
    clear = bytes((4, 2, 0x1D, stage)) + bytes(i % 256 for i in range(size - 4))
    wire = iotc.scramble(clear)
    assert len(wire) == size and wire[:16] != clear[:16]
    assert iotc.unscramble(wire) == clear
    if stage == 11 and size > 64:  # only the beginning is obfuscated
        assert wire[64:] == clear[64:]


def test_scramble_known_bytes() -> None:
    # An empty keep-alive: header and the "Charlie" key leave a fixed pattern.
    wire = iotc.scramble(iotc.build(iotc.P2P_ALIVE, 0x21, bytes(8), stage=10))
    assert wire.hex() == "6c6c9dec40d140ca3d2de82dc0eecad8206c726168656943"


def test_invalid_packets() -> None:
    assert iotc.parse(b"short") is None
    assert iotc.parse(bytes(40)) is None
    with pytest.raises(DashcamError, match="invalid dashcam UID") as err:
        IotcSession("short", "eu")
    assert err.value.fatal


def test_master_host() -> None:
    assert iotc.master_host("eu", "realm") == "eu-c-master-realm.iotcplatform.com"
    assert iotc.master_host("CN", "realm") == "cn-c-master-realm.kalay.net.cn"
    assert iotc.master_host(None, "realm").startswith("eu-")


# -- session --------------------------------------------------------------- #


async def test_direct_session(camera) -> None:
    fake = await camera()
    session = IotcSession(UID, "eu")
    await session.connect(5)
    assert session.mode == "p2p"
    await session.close()
    await asyncio.sleep(0.05)
    assert fake.closed == 3
    assert session.closed.is_set()


async def test_relay_when_no_direct_path(camera) -> None:
    fake = await camera(direct=False)
    session = IotcSession(UID, "eu")
    await session.connect(5)
    assert session.mode == "relay"
    await session.close()
    await asyncio.sleep(0.05)
    assert fake.closed == 3


@pytest.mark.skipif(sys.platform == "win32", reason="closed local ports stop the UDP reader of asyncio")
async def test_relay_then_direct(camera, echo_server) -> None:
    """Symmetric NAT: the session starts on the relay and moves when the port is found."""
    fake = await camera(tcp_port=echo_server, port_shift=9)
    session, tunnel = await _open_tunnel()
    assert session.mode == "relay"
    await tunnel.login(TOKEN, 5)
    reader, writer = await asyncio.open_connection("127.0.0.1", await tunnel.map_port(80))
    for _ in range(300):
        if session.mode != "relay":
            break
        await asyncio.sleep(0.01)
    assert session.mode == "p2p"
    assert iotc.KNOCK_PORT in fake.kinds
    writer.write(b"50000\n")
    assert len(await asyncio.wait_for(reader.read(-1), 10)) == 50_000
    assert iotc.P2P_DATA_OUT in fake.kinds
    writer.close()
    await tunnel.close()
    await session.close()


async def test_offline_dashcam(camera) -> None:
    await camera(online=False)
    session = IotcSession(UID, "eu")
    with pytest.raises(DashcamError, match="not connected to the TUTK servers") as err:
        await session.connect(0.4)
    assert err.value.offline and not err.value.fatal
    await session.close()


async def test_session_closed_by_the_dashcam(camera) -> None:
    fake = await camera()
    session = IotcSession(UID, "eu")
    await session.connect(5)
    for _ in range(20):
        if fake._client:
            break
        await asyncio.sleep(0.01)
    fake.close_session()
    await asyncio.wait_for(session.closed.wait(), 2)
    assert "closed the session" in str(session.close_reason)
    await session.close()


# -- tunnel ---------------------------------------------------------------- #


async def _open_tunnel() -> tuple[IotcSession, Tunnel]:
    session = IotcSession(UID, "eu")
    await session.connect(5)
    tunnel = Tunnel(session, 2)
    while not tunnel.rdt.heard:
        session.send(1, b"tunnelav")
        await asyncio.sleep(0.01)
    return session, tunnel


@pytest.mark.parametrize("options", [{}, {"direct": False}, {"loss": 0.1}], ids=["direct", "relay", "lossy"])
async def test_tunnel(camera, echo_server, options) -> None:
    fake = await camera(tcp_port=echo_server, **options)
    session, tunnel = await _open_tunnel()
    await tunnel.login(TOKEN, 5)
    port = await tunnel.map_port(80)

    async def ask(size: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"%d\n" % size)
        data = await asyncio.wait_for(reader.read(-1), 20)
        assert data == bytes(i * 7 % 251 for i in range(size))
        writer.close()

    await asyncio.gather(ask(10), ask(150_000), ask(3000))
    assert fake.ports == [80, 80, 80]
    await tunnel.close()
    await session.close()


@pytest.mark.parametrize("loss", [0, 0.3])
async def test_close_reaches_the_dashcam(camera, socket_enabled, loss) -> None:
    """What was just written, and the end of the connection, arrive before the tunnel closes."""
    received = asyncio.get_running_loop().create_future()

    async def keep(reader, writer) -> None:
        received.set_result(await reader.read(-1))
        writer.close()

    server = await asyncio.start_server(keep, "127.0.0.1", 0)
    fake = await camera(tcp_port=server.sockets[0].getsockname()[1])
    session, tunnel = await _open_tunnel()
    await tunnel.login(TOKEN, 5)
    _reader, writer = await asyncio.open_connection("127.0.0.1", await tunnel.map_port(554))
    while not fake.ports:
        await asyncio.sleep(0.01)
    fake.loss = loss
    writer.write(b"TEARDOWN")
    await asyncio.sleep(0.02)
    await tunnel.close()
    await session.close()
    assert await asyncio.wait_for(received, 2) == b"TEARDOWN"
    writer.close()
    server.close()


async def test_tunnel_login_refused(camera) -> None:
    fake = await camera()
    fake.login_status = -1
    session, tunnel = await _open_tunnel()
    with pytest.raises(DashcamError, match="refused the tunnel token") as err:
        await tunnel.login(TOKEN, 5)
    assert err.value.fatal
    await tunnel.close()
    await session.close()


async def test_local_readers_see_the_end(camera, socket_enabled) -> None:
    """A dashcam that goes away must not leave the RTSP reader waiting."""

    async def silent(reader, writer) -> None:
        await reader.read(-1)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    fake = await camera(tcp_port=server.sockets[0].getsockname()[1])
    session, tunnel = await _open_tunnel()
    await tunnel.login(TOKEN, 5)
    reader, writer = await asyncio.open_connection("127.0.0.1", await tunnel.map_port(554))
    writer.write(b"hello")
    await asyncio.sleep(0.1)
    fake.close_session()
    assert await asyncio.wait_for(reader.read(-1), 2) == b""
    writer.close()
    await tunnel.close()
    await session.close()
    server.close()


# -- video ----------------------------------------------------------------- #


def test_frames_out_of_order() -> None:
    key, delta = bytes(range(256)) * 12, b"\x41" * 30
    packets = chunks(1, key, KEY_INFO, seq=0xFFFE)  # the chunk numbers wrap around
    packets += chunks(2, delta, DELTA_INFO, seq=2)
    packets[0], packets[1], packets[-1], packets[-2] = packets[1], packets[0], packets[-2], packets[-1]
    assembler = FrameAssembler()
    frames = [frame for packet in packets for frame in assembler.feed(packet)]
    assert [(f.data, f.info) for f in frames] == [(key, KEY_INFO), (delta, DELTA_INFO)]


def test_lost_chunk_is_a_gap() -> None:
    assembler = FrameAssembler()
    packets = chunks(1, b"k" * 3000, KEY_INFO, seq=2)
    del packets[1]
    for number in range(2, 6):
        packets += chunks(number, b"d" * 10, DELTA_INFO, seq=number * 10)
    frames = [frame for packet in packets for frame in assembler.feed(packet)]
    assert [frame.data for frame in frames] == [None] + [b"d" * 10] * 4


async def test_av_client(camera) -> None:
    fake = await camera(loss=0.2)
    fake.random.seed(3)
    session = IotcSession(UID, "eu")
    await session.connect(5)
    client = AvClient(session, 3, "terry", "xiaoming")
    await client.start(5)
    client.ioctrl(0x1FF, bytes(8))
    client.ioctrl(0x900, b"\x01")
    for _ in range(100):
        if len(fake.ioctrls) == 2:
            break
        await asyncio.sleep(0.02)
    assert sorted(fake.ioctrls) == [(3, 0x1FF, bytes(8)), (3, 0x900, b"\x01")]
    client.stop()
    await session.close()


# -- whole connection ------------------------------------------------------ #


async def test_rear_camera(camera, monkeypatch) -> None:
    """Connection, front camera, switch, frames of the rear camera, close."""
    fake = await camera()
    key, delta = b"\0\0\0\x01\x67" + b"k" * 5000, b"\0\0\0\x01\x41" + b"d" * 50
    fake.video = [(key, KEY_INFO), (delta, DELTA_INFO)]
    conn = DashcamConnection(UID, TOKEN, "eu")
    conn._av_switch = True
    monkeypatch.setattr(conn, "authorize_stream", lambda: None)
    stop = threading.Event()

    def run() -> list:
        conn.connect(attempts=1)
        conn.start_video("rear")
        reader = conn.read_frames(stop)
        frames = [next(reader), next(reader)]
        assert conn.connection_mode == "p2p+av"
        conn.close()
        return frames

    frames = await asyncio.wait_for(asyncio.to_thread(run), 20)
    assert [(f.data, f.keyframe, f.codec) for f in frames] == [(key, True, "h264"), (delta, False, "h264")]
    assert fake.ioctrls[:3] == [(3, 0x1FF, bytes(8)), (3, 0x900, b"\x01"), (4, 0x1FF, bytes(8))]
    await asyncio.sleep(0.05)
    assert sorted(fake.ioctrls[3:]) == [(3, 0x2FF, bytes(8)), (4, 0x2FF, bytes(8))]
    assert fake.closed == 3
    assert conn.connection_mode is None


async def test_no_rear_video_ends_the_session(camera, monkeypatch) -> None:
    await camera()
    conn = DashcamConnection(UID, TOKEN, "eu")
    conn._av_switch = True
    monkeypatch.setattr(conn, "authorize_stream", lambda: None)
    monkeypatch.setattr(dashcam_module, "FRONT_BEFORE_SWITCH_TIMEOUT", 0.1)
    monkeypatch.setattr(dashcam_module, "AV_FIRST_FRAME_TIMEOUT", 0.3)

    def run() -> None:
        conn.connect(attempts=1)
        conn.start_video("rear")
        try:
            next(conn.read_frames(threading.Event()))
        finally:
            conn.close()

    with pytest.raises(DashcamError, match="no video from the rear camera on AV channel 4"):
        await asyncio.wait_for(asyncio.to_thread(run), 20)


async def test_abort_while_connecting(camera) -> None:
    """Stopping a live view does not wait for the timeouts of the connection."""
    fake = await camera()
    fake.server.handler = lambda *args: None  # the servers never answer
    conn = DashcamConnection(UID, TOKEN, "eu")
    started = asyncio.get_running_loop().time()
    connecting = asyncio.create_task(asyncio.to_thread(conn.connect))
    await asyncio.sleep(0.2)
    conn.abort()
    with pytest.raises(DashcamError, match="stopped"):
        await asyncio.wait_for(connecting, 10)
    assert asyncio.get_running_loop().time() - started < 3


async def test_stalled_video_ends_the_session(camera, monkeypatch) -> None:
    fake = await camera()
    fake.video = [(b"\0\0\0\x01\x67" + b"k" * 50, KEY_INFO)]  # one frame, then nothing
    conn = DashcamConnection(UID, TOKEN, "eu")
    conn._av_switch = True
    monkeypatch.setattr(conn, "authorize_stream", lambda: None)
    monkeypatch.setattr(dashcam_module, "AV_STALL_TIMEOUT", 0.3)

    def run() -> None:
        conn.connect(attempts=1)
        conn.start_video("rear")
        try:
            for _frame in conn.read_frames(threading.Event()):
                pass
        finally:
            conn.close()

    with pytest.raises(DashcamError, match="stopped sending the rear camera"):
        await asyncio.wait_for(asyncio.to_thread(run), 20)

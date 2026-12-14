"""RTSP client against a fake dashcam RTSP server."""

from __future__ import annotations

import base64
import socket
import struct
import threading
import time

import pytest

from custom_components.seventymai.p2p import rtsp

SPS = bytes([0x67, 0x64, 0x00, 0x1F, 0xAC])
PPS = bytes([0x68, 0xEE, 0x3C, 0x80])
IDR = bytes([0x65]) + bytes(range(200)) * 10  # 2001 bytes: needs FU-A
SLICE = bytes([0x41]) + b"p" * 50

SDP = (
    "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=live\r\nt=0 0\r\n"
    "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
    f"a=fmtp:96 packetization-mode=1;sprop-parameter-sets={base64.b64encode(SPS).decode()},"
    f"{base64.b64encode(PPS).decode()}\r\n"
    "a=control:track1\r\n"
)


def rtp(payload: bytes, seq: int, ts: int, marker: bool) -> bytes:
    header = struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | 96, seq, ts, 1234)
    packet = header + payload
    return b"$\x00" + struct.pack(">H", len(packet)) + packet


def fu_a(nal: bytes, size: int = 600) -> list[bytes]:
    indicator = (nal[0] & 0xE0) | 28
    body = nal[1:]
    chunks = [body[i : i + size] for i in range(0, len(body), size)]
    out = []
    for i, chunk in enumerate(chunks):
        header = nal[0] & 0x1F
        if i == 0:
            header |= 0x80
        if i == len(chunks) - 1:
            header |= 0x40
        out.append(bytes([indicator, header]) + chunk)
    return out


def stap_a(*nals: bytes) -> bytes:
    return bytes([24]) + b"".join(struct.pack(">H", len(n)) + n for n in nals)


class FakeRtspServer:
    def __init__(self, inline_parameter_sets: bool = False, *, rtcp_only: bool = False) -> None:
        self.rtcp_only = rtcp_only
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.inline = inline_parameter_sets
        self.methods: list[str] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        conn, _ = self.sock.accept()
        with conn:
            buf = b""
            while True:
                while b"\r\n\r\n" not in buf:
                    try:
                        data = conn.recv(4096)
                    except OSError:
                        return
                    if not data:
                        return
                    buf += data
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode().split("\r\n")
                method = lines[0].split(" ")[0]
                self.methods.append(method)
                cseq = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("cseq"))
                body = SDP if method == "DESCRIBE" else ""
                extra = "Session: 12345678;timeout=60\r\n" if method in ("SETUP", "PLAY") else ""
                if method == "DESCRIBE":
                    extra += "Content-Type: application/sdp\r\n"
                answer = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n{extra}Content-Length: {len(body)}\r\n\r\n{body}"
                conn.sendall(answer.encode())
                if method == "PLAY":
                    self._stream(conn)
                if method == "TEARDOWN":
                    return

    def _stream(self, conn: socket.socket) -> None:
        if self.rtcp_only:
            # Like the T800 after setwifistream: the session stays up, no video comes.
            for _ in range(30):
                try:
                    conn.sendall(b"$\x01\x00\x04abcd")
                except OSError:
                    return
                time.sleep(0.05)
            return
        packets = []
        if self.inline:
            packets.append(rtp(stap_a(SPS, PPS), 1, 1000, False))
        frags = fu_a(IDR)
        packets += [rtp(f, 2 + i, 1000, i == len(frags) - 1) for i, f in enumerate(frags)]
        packets.append(b"$\x01\x00\x04abcd")  # RTCP on channel 1: ignored
        packets.append(rtp(SLICE, 10, 4000, True))
        conn.sendall(b"".join(packets))

    def close(self) -> None:
        self.sock.close()


@pytest.mark.parametrize("inline", [False, True])
def test_rtsp_access_units(inline: bool) -> None:
    server = FakeRtspServer(inline)
    client = rtsp.RtspClient(f"rtsp://127.0.0.1:{server.port}/livestream/12", timeout=5)
    stop = threading.Event()
    try:
        client.open()
        units = []
        for unit in client.access_units(stop):
            units.append(unit)
            if len(units) == 2:
                break
    finally:
        client.close()
        server.close()
    server.thread.join(5)
    assert server.methods == ["DESCRIBE", "SETUP", "PLAY", "TEARDOWN"]
    key, delta = units
    assert key.keyframe and not delta.keyframe
    # SPS/PPS come first (from the SDP when the stream does not carry them).
    assert key.data == rtsp.START_CODE + SPS + rtsp.START_CODE + PPS + rtsp.START_CODE + IDR
    assert delta.data == rtsp.START_CODE + SLICE
    assert (key.timestamp, delta.timestamp) == (1000, 4000)
    assert client.codec == "H264"


def test_rtsp_without_video_is_a_stall() -> None:
    """Only RTCP flows: give up after the timeout and say what came instead."""
    server = FakeRtspServer(rtcp_only=True)
    client = rtsp.RtspClient(f"rtsp://127.0.0.1:{server.port}/livestream/12", timeout=0.5)
    try:
        client.open()
        with pytest.raises(rtsp.RtspError, match=r"no video for 0 s \(received \{'ch1/4b': \d+\}\)"):
            list(client.access_units(threading.Event()))
    finally:
        client.close()
        server.close()
    server.thread.join(5)


def test_parse_sdp() -> None:
    codec, control, sets = rtsp.parse_sdp(SDP)
    assert (codec, control, sets) == ("H264", "track1", [SPS, PPS])


def test_depacketizer_flushes_on_lost_marker() -> None:
    dep = rtsp.H264Depacketizer()
    assert dep.push(SLICE, 1, False) is None
    unit = dep.push(SLICE, 2, True)  # new timestamp: the previous unit is complete
    assert unit is not None and unit.timestamp == 1


def test_fu_a_without_start_is_dropped() -> None:
    dep = rtsp.H264Depacketizer()
    frags = fu_a(IDR)
    assert dep.push(frags[1], 1, False) is None
    assert dep.push(frags[-1], 1, True) is None


def test_refuses_other_codecs(monkeypatch) -> None:
    monkeypatch.setattr(rtsp, "parse_sdp", lambda sdp: ("H265", None, []))
    server = FakeRtspServer()
    client = rtsp.RtspClient(f"rtsp://127.0.0.1:{server.port}/x", timeout=5)
    with pytest.raises(rtsp.RtspError, match="unsupported codec H265"):
        client.open()
    client.close()
    server.close()

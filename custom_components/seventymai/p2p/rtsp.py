"""Minimal RTSP client (RTP over TCP) turning H.264 into Annex-B access units.

The 70mai 4G dashcams expose ``rtsp://<dashcam>:554/livestream/12``, showing
the camera chosen with ``setwifistream.cgi``; through the P2P tunnel the port
is mapped on ``127.0.0.1``. No authentication is required once
the stream license handshake has been done (see :mod:`.handshake`).
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import dataclass
import logging
import re
import socket
import struct
import threading
import time

_LOGGER = logging.getLogger(__name__)

START_CODE = b"\x00\x00\x00\x01"
KEEPALIVE_SECONDS = 25
READ_TIMEOUT = 10
TEARDOWN_TIMEOUT = 2
MAX_ACCESS_UNIT = 4 * 1024 * 1024


class RtspError(Exception):
    """The RTSP server refused the request or the stream broke."""


@dataclass(slots=True)
class AccessUnit:
    data: bytes  # Annex-B
    keyframe: bool
    timestamp: int  # RTP clock (90 kHz)


class H264Depacketizer:
    """RFC 6184: single NAL units, STAP-A and FU-A (non-interleaved mode)."""

    def __init__(self, parameter_sets: list[bytes] | None = None) -> None:
        self.parameter_sets = parameter_sets or []
        self._nals: list[bytes] = []
        self._fu: bytearray | None = None
        self._timestamp: int | None = None
        self._sent_parameter_sets = False

    def push(self, payload: bytes, timestamp: int, marker: bool) -> AccessUnit | None:
        unit = None
        if self._timestamp is not None and timestamp != self._timestamp and self._nals:
            unit = self._flush()  # a lost marker: the timestamp changed
        self._timestamp = timestamp
        self._add_payload(payload)
        if marker and self._nals:
            return self._flush() if unit is None else unit
        return unit

    def _add_payload(self, payload: bytes) -> None:
        if not payload:
            return
        nal_type = payload[0] & 0x1F
        if 1 <= nal_type <= 23:
            self._nals.append(payload)
        elif nal_type == 24:  # STAP-A
            pos = 1
            while pos + 2 <= len(payload):
                (size,) = struct.unpack_from(">H", payload, pos)
                pos += 2
                if size and pos + size <= len(payload):
                    self._nals.append(payload[pos : pos + size])
                pos += size
        elif nal_type == 28 and len(payload) >= 2:  # FU-A
            header = payload[1]
            if header & 0x80:  # start
                self._fu = bytearray([(payload[0] & 0xE0) | (header & 0x1F)])
            if self._fu is None:
                return  # lost the start: drop the fragment
            self._fu += payload[2:]
            if len(self._fu) > MAX_ACCESS_UNIT:
                self._fu = None
            elif header & 0x40:  # end
                self._nals.append(bytes(self._fu))
                self._fu = None

    def _flush(self) -> AccessUnit:
        nals, self._nals = self._nals, []
        types = {nal[0] & 0x1F for nal in nals}
        keyframe = 5 in types
        if keyframe and not self._sent_parameter_sets and not ({7, 8} <= types):
            nals = self.parameter_sets + nals
        if keyframe:
            self._sent_parameter_sets = True
        data = b"".join(START_CODE + nal for nal in nals)
        return AccessUnit(data, keyframe, self._timestamp or 0)


def parse_sdp(sdp: str) -> tuple[str | None, str | None, list[bytes]]:
    """Return (codec, control of the video track, H.264 parameter sets)."""
    codec = control = None
    parameter_sets: list[bytes] = []
    in_video = False
    for line in sdp.splitlines():
        if line.startswith("m="):
            in_video = line.startswith("m=video")
        elif in_video and line.startswith("a=rtpmap:"):
            match = re.match(r"a=rtpmap:\d+\s+([\w.-]+)/", line)
            codec = match.group(1).upper() if match else codec
        elif in_video and line.startswith("a=control:"):
            control = line[len("a=control:") :].strip()
        elif in_video and line.startswith("a=fmtp:") and "sprop-parameter-sets=" in line:
            sets = line.split("sprop-parameter-sets=", 1)[1].split(";", 1)[0]
            for item in sets.split(","):
                try:
                    parameter_sets.append(base64.b64decode(item.strip()))
                except ValueError:
                    continue
    return codec, control, [p for p in parameter_sets if p]


class RtspClient:
    """Blocking client: use from a thread."""

    def __init__(self, url: str, *, timeout: float = READ_TIMEOUT) -> None:
        self.url = url
        self.timeout = timeout
        self.session: str | None = None
        self.codec: str | None = None
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._cseq = 0
        self._give_up_at: float | None = None
        self._parameter_sets: list[bytes] = []

    # --------------------------------------------------------------- protocol

    def _request(self, method: str, url: str, headers: dict[str, str] | None = None) -> tuple[int, dict, str]:
        assert self._sock is not None
        self._cseq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self._cseq}", "User-Agent: seventymai"]
        if self.session:
            lines.append(f"Session: {self.session}")
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self._sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        while True:
            status, resp_headers, body = self._read_response()
            if resp_headers.get("cseq", str(self._cseq)) == str(self._cseq):
                return status, resp_headers, body

    def _read_response(self) -> tuple[int, dict, str]:
        while True:
            # Skip interleaved RTP that may arrive before the answer.
            while self._buf[:1] == b"$":
                self._read_exact(4)
                (size,) = struct.unpack_from(">H", self._buf, 2)
                self._read_exact(4 + size)
                del self._buf[: 4 + size]
            end = self._buf.find(b"\r\n\r\n")
            if end >= 0:
                break
            self._fill()
        head = self._buf[:end].decode("latin-1")
        del self._buf[: end + 4]
        lines = head.split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("RTSP/"):
            raise RtspError(f"unexpected answer {lines[0]!r}")
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or 0)
        self._read_exact(length)
        body = self._buf[:length].decode("utf-8", "replace")
        del self._buf[:length]
        return int(parts[1]), headers, body

    def _fill(self) -> None:
        assert self._sock is not None
        if self._give_up_at is not None and time.monotonic() > self._give_up_at:
            raise RtspError("no answer")
        try:
            chunk = self._sock.recv(65536)
        except TimeoutError as err:
            raise RtspError("the dashcam stopped sending") from err
        if not chunk:
            raise RtspError("connection closed by the dashcam")
        self._buf += chunk

    def _read_exact(self, size: int) -> None:
        while len(self._buf) < size:
            self._fill()

    def _track_url(self, control: str | None) -> str:
        if not control or control == "*":
            return self.url
        if control.startswith("rtsp://"):
            return control
        return self.url.rstrip("/") + "/" + control

    # -------------------------------------------------------------------- API

    def open(self) -> None:
        host, port = self._host_port()
        self._sock = socket.create_connection((host, port), timeout=self.timeout)
        self._sock.settimeout(self.timeout)
        status, headers, sdp = self._request("DESCRIBE", self.url, {"Accept": "application/sdp"})
        if status != 200:
            raise RtspError(f"DESCRIBE answered {status}")
        self.codec, control, self._parameter_sets = parse_sdp(sdp)
        if self.codec != "H264":
            raise RtspError(f"unsupported codec {self.codec}")
        base = headers.get("content-base")
        if base:
            self.url = base.rstrip("/")
        status, headers, _ = self._request(
            "SETUP", self._track_url(control), {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"}
        )
        if status != 200:
            raise RtspError(f"SETUP answered {status}")
        self.session = headers.get("session", "").split(";", 1)[0] or None
        status, _, _ = self._request("PLAY", self.url, {"Range": "npt=0.000-"})
        if status != 200:
            raise RtspError(f"PLAY answered {status}")
        _LOGGER.debug("RTSP playing %s (session %s)", self.url, self.session)

    def _host_port(self) -> tuple[str, int]:
        match = re.match(r"rtsp://([^/:]+)(?::(\d+))?", self.url)
        if not match:
            raise RtspError(f"bad URL {self.url}")
        return match.group(1), int(match.group(2) or 554)

    def access_units(self, stop: threading.Event) -> Iterator[AccessUnit]:
        """Yield H.264 access units until ``stop`` is set."""
        depacketizer = H264Depacketizer(self._parameter_sets)
        last_keepalive = last_unit = time.monotonic()
        # What arrived since the last video unit, for the error message.
        seen: dict[str, int] = {}
        while not stop.is_set():
            if time.monotonic() - last_keepalive > KEEPALIVE_SECONDS:
                self._send_keepalive()
                last_keepalive = time.monotonic()
            if time.monotonic() - last_unit > self.timeout:
                # RTCP or keep-alive answers alone do not count as video.
                raise RtspError(f"no video for {self.timeout:.0f} s (received {seen or 'nothing'})")
            self._read_exact(1)
            if self._buf[:1] != b"$":
                self._read_response()  # keep-alive answer or server message
                seen["rtsp"] = seen.get("rtsp", 0) + 1
                continue
            self._read_exact(4)
            channel = self._buf[1]
            (size,) = struct.unpack_from(">H", self._buf, 2)
            self._read_exact(4 + size)
            packet = bytes(self._buf[4 : 4 + size])
            del self._buf[: 4 + size]
            kind = f"ch{channel}" + (f"/pt{packet[1] & 0x7F}" if len(packet) >= 12 else f"/{len(packet)}b")
            if channel != 0 or len(packet) < 12:
                seen[kind] = seen.get(kind, 0) + 1
                continue  # RTCP or garbage
            unit = _rtp_unit(depacketizer, packet)
            if unit is not None:
                last_unit = time.monotonic()
                seen.clear()
                yield unit
            else:
                seen[kind] = seen.get(kind, 0) + 1

    def _send_keepalive(self) -> None:
        assert self._sock is not None
        self._cseq += 1
        lines = [f"GET_PARAMETER {self.url} RTSP/1.0", f"CSeq: {self._cseq}"]
        if self.session:
            lines.append(f"Session: {self.session}")
        self._sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

    def close(self) -> None:
        """Stop the stream and wait until the dashcam has done it.

        A stream left open takes frames away from the next live view.
        """
        if self._sock is None:
            return
        started = time.monotonic()
        try:
            self._sock.settimeout(TEARDOWN_TIMEOUT)
            self._give_up_at = started + TEARDOWN_TIMEOUT
            status, _, _ = self._request("TEARDOWN", self.url)
            _LOGGER.debug("RTSP stream closed (%d) in %.1f s", status, time.monotonic() - started)
        except (OSError, RtspError, ValueError) as err:
            _LOGGER.debug("RTSP stream closed without an answer: %s", err)
        finally:
            self._sock.close()
            self._sock = None


def _rtp_unit(depacketizer: H264Depacketizer, packet: bytes) -> AccessUnit | None:
    first, second = packet[0], packet[1]
    if first >> 6 != 2:
        return None
    offset = 12 + 4 * (first & 0x0F)
    if first & 0x10 and len(packet) >= offset + 4:  # header extension
        (words,) = struct.unpack_from(">H", packet, offset + 2)
        offset += 4 + 4 * words
    end = len(packet)
    if first & 0x20 and end > offset:  # padding
        end -= packet[-1]
    if offset >= end:
        return None
    (timestamp,) = struct.unpack_from(">I", packet, 4)
    return depacketizer.push(packet[offset:end], timestamp, bool(second & 0x80))

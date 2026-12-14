"""A connection to the dashcam that needs no network."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

from custom_components.seventymai.p2p import DashcamError, Frame

KEY = b"\x00\x00\x00\x01\x65" + b"k" * 50
DELTA = b"\x00\x00\x00\x01\x41" + b"d" * 20


class FakeConnection:
    """Plays a key frame and another frame, then what is put in ``video`` (None ends it)."""

    opened: list[FakeConnection] = []
    fail_with: str | None = None
    hang = False  # never connects
    menu: dict[str, Any] = {}
    refuse: dict[str, str] = {}
    changes: list[dict[str, str]] = []  # of all the connections

    @classmethod
    def reset(cls) -> None:
        cls.opened, cls.fail_with, cls.hang = [], None, False
        cls.menu, cls.refuse, cls.changes = {"key_volume": "1"}, {}, []

    def __init__(self, uid, token, region, *, user_id=None, public_key=None) -> None:
        self.credentials = (uid, token, region, user_id, public_key)
        self.camera: str | None = None
        self.closed = False
        self.aborted = threading.Event()
        self.video: queue.Queue[Frame | None] = queue.Queue()
        self.opened.append(self)

    def connect(self, stop: threading.Event | None = None) -> None:
        if self.hang:
            self.aborted.wait(10)
            raise DashcamError("stopped", fatal=True)
        if self.fail_with:
            raise DashcamError(self.fail_with)

    def abort(self) -> None:
        self.aborted.set()

    def open_cgi(self) -> None:
        pass

    def settings(self, changes: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        self.changes.append(changes)
        errors = {name: self.refuse[name] for name in changes if name in self.refuse}
        self.menu.update({k: v for k, v in changes.items() if k not in errors})
        return dict(self.menu), errors

    def start_video(self, camera: str) -> None:
        self.camera = camera

    def read_frames(self, stop: threading.Event):
        yield Frame(DELTA, False, "h264", 0)  # useless without its key frame
        yield Frame(KEY, True, "h264", 1)
        yield Frame(DELTA, False, "h264", 2)
        while not stop.is_set():
            try:
                frame = self.video.get_nowait()
            except queue.Empty:
                time.sleep(0.005)
                continue
            if frame is None:
                raise DashcamError("the dashcam closed the session")
            yield frame

    def close(self) -> None:
        self.closed = True

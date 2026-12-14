"""Shared fixtures."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":  # pragma: no cover - local runs only, CI is Linux
    import pytest_socket

    # The Windows event loop needs a loopback socket pair to start, which the
    # Home Assistant test plugin would block.
    pytest_socket.disable_socket = lambda *args, **kwargs: None

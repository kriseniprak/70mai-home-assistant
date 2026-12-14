"""Exceptions raised by the 70mai cloud client."""

from __future__ import annotations


class MaiError(Exception):
    """Base error of the 70mai client."""


class MaiConnectionError(MaiError):
    """The server could not be reached (network error, timeout, HTTP 5xx)."""


class MaiAuthError(MaiError):
    """Wrong credentials, wrong region or rejected signature."""


class MaiTokenInvalidError(MaiAuthError):
    """The session token was invalidated (usually: someone logged in elsewhere).

    70mai allows a single active session per account: logging into the
    mobile app invalidates the token held by Home Assistant and vice versa.
    """


class MaiApiError(MaiError):
    """The server answered with ``error: true``."""

    def __init__(self, path: str, code: int | None, message: str | None) -> None:
        from .const import ERROR_MESSAGES

        meaning = ERROR_MESSAGES.get(code) if isinstance(code, int) else None
        text = f"{path} failed: [{code}] {message}"
        super().__init__(f"{text} ({meaning})" if meaning else text)
        self.path = path
        self.code = code
        self.message = message


class MaiLiveError(MaiError):
    """The live view could not be started."""

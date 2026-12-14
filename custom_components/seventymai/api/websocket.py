"""Cloud WebSocket of the 70mai app (package ``com.banya.socket``).

Protocol:

1. ``getWebsocketAddressForApp(deviceId)`` returns ``websocketAddress``,
   ``websocketToken`` and ``websocketAesKey`` (base64).
2. After connecting, the client sends the plain JSON
   ``{"type": 100000, "token": <websocketToken>, "ts": <ms>}``.
3. The server answers in plain JSON ``{"type": 10000, "obj": {"code": 200}}``.
4. From then on every frame, in both directions, is the JSON document
   encrypted with AES/ECB/PKCS5 and base64 encoded.

Requests look like ``{"type", "deviceId", "ts", "obj": {"operateId"}}``; the
answer has a type with the same last three digits and carries
``obj.object.orignOperateId`` (sic) plus ``obj.code`` (200 = success).
Unsolicited notifications include real-time positions (20003) and
lost-mode tracking status (90002).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import logging
import time
from typing import Any

import aiohttp

from . import const
from .exceptions import MaiConnectionError, MaiError
from .models import WebsocketInfo
from .signing import ws_decrypt, ws_encrypt

_LOGGER = logging.getLogger(__name__)

NotificationCallback = Callable[[int, dict[str, Any]], None]


class MaiWebSocket:
    """One authenticated WebSocket session bound to a device."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        device_id: str,
        info: WebsocketInfo,
        on_notification: NotificationCallback | None = None,
    ) -> None:
        self._session = session
        self.device_id = device_id
        self._info = info
        self._on_notification = on_notification
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_types: dict[str, int] = {}
        self._authenticated = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed and self._authenticated.is_set()

    async def connect(self, timeout: float = 15) -> None:
        try:
            self._ws = await self._session.ws_connect(
                self._info.address, heartbeat=30, timeout=aiohttp.ClientWSTimeout(ws_close=10)
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MaiConnectionError(f"websocket connect failed: {err}") from err
        await self._ws.send_str(
            json.dumps({"type": const.WS_TYPE_AUTH, "token": self._info.token, "ts": int(time.time() * 1000)})
        )
        self._reader = asyncio.get_running_loop().create_task(self._read_loop())
        try:
            await asyncio.wait_for(self._authenticated.wait(), timeout)
        except TimeoutError as err:
            await self.close()
            raise MaiConnectionError("websocket authentication timed out") from err

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None
        if self._ws and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        self._authenticated.clear()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MaiConnectionError("websocket closed"))
        self._pending.clear()

    async def request(self, msg_type: int, timeout: float = 15) -> dict[str, Any]:
        """Send a command and wait for its answer (``obj`` of the reply)."""
        if not self.connected or self._ws is None:
            raise MaiConnectionError("websocket not connected")
        ts = int(time.time() * 1000)
        operate_id = f"WsRequest-{ts}"
        payload = {"type": msg_type, "deviceId": self.device_id, "ts": ts, "obj": {"operateId": operate_id}}
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[operate_id] = future
        self._pending_types[operate_id] = msg_type
        try:
            await self._ws.send_str(ws_encrypt(json.dumps(payload), self._info.aes_key))
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as err:
            raise MaiError(f"no answer to websocket request {msg_type}") from err
        finally:
            self._pending.pop(operate_id, None)
            self._pending_types.pop(operate_id, None)

    async def call_device(self, timeout: float = 15) -> bool:
        """Ask the cloud to wake the dashcam up (returns True when accepted)."""
        answer = await self.request(const.WS_TYPE_CALL_DEVICE, timeout)
        return answer.get("code") == 200

    async def _read_loop(self) -> None:
        assert self._ws is not None
        first = True
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                if first:
                    first = False
                    self._handle_auth(msg.data)
                    continue
                try:
                    text = ws_decrypt(msg.data, self._info.aes_key)
                    data = json.loads(text)
                except (ValueError, TypeError) as err:
                    _LOGGER.debug("Undecodable websocket frame: %s", err)
                    continue
                self._dispatch(data)
        finally:
            self._authenticated.clear()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(MaiConnectionError("websocket closed"))

    def _handle_auth(self, text: str) -> None:
        try:
            data = json.loads(text)
        except ValueError:
            _LOGGER.debug("Unexpected websocket auth frame")
            return
        code = (data.get("obj") or {}).get("code")
        if data.get("type") == const.WS_TYPE_AUTH_RESULT and code == 200:
            self._authenticated.set()
        else:
            _LOGGER.warning("70mai websocket authentication refused: %s", data)

    def _dispatch(self, data: dict[str, Any]) -> None:
        msg_type = int(data.get("type") or 0)
        obj = data.get("obj") or {}
        payload = obj.get("object")
        if isinstance(payload, str):
            with contextlib.suppress(ValueError):
                payload = json.loads(payload)
        origin = payload.get("orignOperateId") if isinstance(payload, dict) else None
        if origin and origin in self._pending:
            future = self._pending[origin]
            if not future.done():
                future.set_result(obj)
            return
        # Fall back on the type correlation used by the app (same last 3 digits).
        if origin is None:
            for operate_id, future in list(self._pending.items()):
                if not future.done() and self._pending_types.get(operate_id, -1) % 1000 == msg_type % 1000:
                    future.set_result(obj)
                    return
        if self._on_notification and isinstance(payload, dict):
            self._on_notification(msg_type, payload)

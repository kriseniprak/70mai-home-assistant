"""Cloud WebSocket protocol against a local fake server."""

from __future__ import annotations

import asyncio
import base64
import json

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.seventymai.api import MaiWebSocket
from custom_components.seventymai.api.models import WebsocketInfo
from custom_components.seventymai.api.signing import ws_decrypt, ws_encrypt

AES_KEY = base64.b64encode(b"0123456789abcdef").decode()


async def fake_cloud_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    received = request.app["received"]
    auth = json.loads((await ws.receive()).data)  # plain JSON
    received.append(auth)
    await ws.send_str(json.dumps({"type": 10000, "obj": {"code": 200 if auth["token"] == "ws-token" else 401}}))
    async for msg in ws:
        frame = json.loads(ws_decrypt(msg.data, AES_KEY))
        received.append(frame)
        # A push first, then the answer (matched on the last three digits of the type).
        push = {"type": 20003, "obj": {"code": 200, "object": {"coordinatesLat": 45.1, "coordinatesLng": 9.2}}}
        answer = {"type": 20005, "obj": {"code": 200, "object": {}}}
        for document in (push, answer):
            # The server uses standard base64.
            encrypted = ws_encrypt(json.dumps(document), AES_KEY)
            await ws.send_str(base64.b64encode(base64.urlsafe_b64decode(encrypted)).decode())
    return ws


async def test_auth_wake_and_push() -> None:
    app = web.Application()
    app["received"] = []
    app.router.add_get("/ws", fake_cloud_ws)
    pushes: list[tuple[int, dict]] = []
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        info = WebsocketInfo(address=str(server.make_url("/ws")), token="ws-token", aes_key=AES_KEY)
        socket = MaiWebSocket(session, "dev1", info, on_notification=lambda t, p: pushes.append((t, p)))
        await socket.connect(timeout=5)
        assert socket.connected
        assert await socket.call_device(timeout=5) is True
        await asyncio.sleep(0)
        await socket.close()

    auth, request = app["received"]
    assert auth["type"] == 100000 and auth["token"] == "ws-token"
    assert request["type"] == 200005 and request["deviceId"] == "dev1"
    assert request["obj"]["operateId"].startswith("WsRequest-")
    assert pushes == [(20003, {"coordinatesLat": 45.1, "coordinatesLng": 9.2})]

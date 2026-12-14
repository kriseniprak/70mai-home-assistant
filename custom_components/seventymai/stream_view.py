"""Raw video of the live views over HTTP, for the player of Home Assistant (go2rtc)."""

from __future__ import annotations

from contextlib import aclosing
import secrets

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.hass_dict import HassKey
from yarl import URL

from .const import DOMAIN
from .p2p import LiveFeed

DATA_FEEDS: HassKey[dict[str, LiveFeed]] = HassKey(f"{DOMAIN}_feeds")
STREAM_PATH = f"/api/{DOMAIN}/live"


class LiveStreamView(HomeAssistantView):
    """H.264/H.265 Annex-B of a running live view.

    go2rtc cannot log in: like for the HLS streams of Home Assistant, the random
    id in the URL is the permission, and it ends with the live view.
    """

    url = STREAM_PATH + "/{stream_id}"
    name = f"api:{DOMAIN}:live"
    requires_auth = False

    async def get(self, request: web.Request, stream_id: str) -> web.StreamResponse:
        feed = request.app[KEY_HASS].data[DATA_FEEDS].get(stream_id)
        if feed is None or not feed.streaming:
            raise web.HTTPNotFound
        content_type = "video/h265" if feed.codec == "h265" else "video/h264"
        response = web.StreamResponse(headers={"Content-Type": content_type, "Cache-Control": "no-cache"})
        await response.prepare(request)
        async with aclosing(feed.frames()) as frames:
            try:
                async for data in frames:
                    await response.write(data)
            except ConnectionResetError:
                pass  # the viewer left
        return response


@callback
def async_register(hass: HomeAssistant) -> None:
    hass.data[DATA_FEEDS] = {}
    hass.http.register_view(LiveStreamView)


@callback
def async_stream_url(hass: HomeAssistant, stream_id: str) -> str:
    api = hass.config.api
    assert api is not None
    # httpx: HTTPS for go2rtc without checking the certificate, which is not for this address.
    scheme = "httpx" if api.use_ssl else "http"
    return str(URL.build(scheme=scheme, host=api.host, port=api.port, path=f"{STREAM_PATH}/{stream_id}"))


@callback
def async_publish(hass: HomeAssistant, feed: LiveFeed) -> str:
    """Make a live view readable; return the id of its stream."""
    stream_id = secrets.token_hex(16)
    hass.data[DATA_FEEDS][stream_id] = feed
    return stream_id


@callback
def async_withdraw(hass: HomeAssistant, stream_id: str) -> None:
    hass.data[DATA_FEEDS].pop(stream_id, None)

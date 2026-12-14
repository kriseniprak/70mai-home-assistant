"""Cloud client against a fake 70mai API."""

from __future__ import annotations

from collections import defaultdict, deque
import json
from typing import Any

import pytest

from custom_components.seventymai.api import MaiApiError, MaiClient, MaiTokenInvalidError, Region, const

HOST = const.REGION_HOSTS[Region.EU]


def ok(result: Any) -> dict[str, Any]:
    return {"error": False, "errorCode": 0, "errorMessage": "", "resultBodyObject": result}


def fail(code: int, message: str = "error") -> dict[str, Any]:
    return {"error": True, "errorCode": code, "errorMessage": message, "resultBodyObject": None}


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.reason = "OK" if status == 200 else "Error"
        self._body = body
        self.content = self

    async def text(self) -> str:
        return self._body.decode()

    async def iter_chunked(self, size: int):
        for i in range(0, len(self._body), size):
            yield self._body[i : i + size]

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeCloud:
    """Minimal stand-in for aiohttp.ClientSession: queued answers per URL."""

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], deque[tuple[int, bytes, bool]]] = defaultdict(deque)
        self.calls: dict[tuple[str, str], list[Any]] = defaultdict(list)

    def add(
        self,
        method: str,
        url: str,
        *,
        payload: Any = None,
        body: str | bytes = b"",
        status: int = 200,
        repeat: bool = False,
    ) -> None:
        raw = (
            json.dumps(payload).encode() if payload is not None else (body.encode() if isinstance(body, str) else body)
        )
        self.answers[(method, url)].append((status, raw, repeat))

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._answer("POST", url, kwargs.get("data"))

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._answer("GET", url, None)

    def _answer(self, method: str, url: str, data: Any) -> FakeResponse:
        self.calls[(method, url)].append(data)
        queue = self.answers.get((method, url))
        if not queue:
            raise AssertionError(f"unexpected request {method} {url}")
        status, raw, repeat = queue[0]
        if not repeat:
            queue.popleft()
        return FakeResponse(status, raw)

    def bodies(self, path: str) -> list[dict[str, Any]]:
        return [json.loads(data) for data in self.calls[("POST", HOST + path)]]


@pytest.fixture
def cloud() -> FakeCloud:
    fake = FakeCloud()
    fake.add("POST", HOST + const.EP_GET_TS, payload=ok(1_700_000_000_000), repeat=True)
    return fake


def make_client(cloud: FakeCloud, **kwargs: Any) -> MaiClient:
    return MaiClient(cloud, "me@example.com", "secret", region=Region.EU, install_uuid="UUID-1", **kwargs)  # type: ignore[arg-type]


async def test_login_and_signed_call(cloud) -> None:
    tokens: list[str | None] = []
    cloud.add("POST", HOST + const.EP_LOGIN, payload=ok({"token": "tok-1", "userID": 7}))
    cloud.add("POST", HOST + const.EP_DASHCAM_STATUS, payload=ok({"status": 2, "allowPullAlive": 1}))
    client = make_client(cloud, on_token_change=tokens.append)

    status = await client.get_dashcam_status("dev1")

    assert status.state == "parking"
    assert tokens == ["tok-1"]
    login = cloud.bodies(const.EP_LOGIN)[0]
    assert login["channel"] == const.REGION_CHANNELS[Region.EU]
    assert login["deviceType"] == const.LOGIN_DEVICE_TYPE
    assert len(login["passWord"]) == 32
    call = cloud.bodies(const.EP_DASHCAM_STATUS)[0]
    assert call["token"] == "tok-1" and call["deviceId"] == "dev1" and call["uuid"] == "UUID-1"
    assert call["ts"] >= 1_700_000_000_000  # aligned on the server clock
    assert len(call["sig"]) == 32


async def test_token_invalid_relogin_then_backoff(cloud) -> None:
    cloud.add("POST", HOST + const.EP_LOGIN, payload=ok({"token": "tok-2"}), repeat=True)
    cloud.add("POST", HOST + const.EP_DASHCAM_STATUS, payload=fail(const.ERR_TOKEN_INVALID))
    cloud.add("POST", HOST + const.EP_DASHCAM_STATUS, payload=ok({"status": 1}))
    client = make_client(cloud, token="old")
    client.relogin_backoff = 600

    assert (await client.get_dashcam_status("dev1")).state == "online"
    assert len(cloud.bodies(const.EP_LOGIN)) == 1

    # The working token is taken over by the app: the session is left to it.
    cloud.add("POST", HOST + const.EP_DASHCAM_STATUS, payload=fail(const.ERR_TOKEN_INVALID))
    with pytest.raises(MaiTokenInvalidError):
        await client.get_dashcam_status("dev1")
    with pytest.raises(MaiTokenInvalidError):
        await client.get_dashcam_status("dev1")
    assert len(cloud.bodies(const.EP_LOGIN)) == 1
    assert client.token is None

    # Once the pause is over the client logs in again by itself.
    client._relogin_blocked_until = 0
    cloud.add("POST", HOST + const.EP_DASHCAM_STATUS, payload=ok({"status": 1}))
    assert (await client.get_dashcam_status("dev1")).state == "online"
    assert len(cloud.bodies(const.EP_LOGIN)) == 2


async def test_api_error_message(cloud) -> None:
    cloud.add("POST", HOST + const.EP_TUTK_TOKEN, payload=fail(const.ERR_4G_NOT_ACTIVATED, "x"))
    client = make_client(cloud, token="tok")
    with pytest.raises(MaiApiError, match="not activated") as err:
        await client.get_tutk_token("dev1")
    assert err.value.code == const.ERR_4G_NOT_ACTIVATED


def alarm(alarm_id: str, created: int, alarm_type: int = 101) -> dict[str, Any]:
    return {"id": alarm_id, "alramType": alarm_type, "createTimestamp": created}


async def test_alarm_cursor_paging(cloud) -> None:
    cloud.add("POST", HOST + const.EP_ALARM_LIST_V2, payload=ok([alarm("a", 5000), alarm("b", 4000, 106)]))
    cloud.add("POST", HOST + const.EP_ALARM_LIST_V2, payload=ok([alarm("c", 3000), alarm("d", 1000)]))
    client = make_client(cloud, token="tok")

    alarms = await client.get_alarms("dev1", begin_ms=2000, end_ms=9000, page_count=2, max_pages=5)

    assert [a.alarm_id for a in alarms] == ["a", "b", "c"]  # "d" is before begin_ms
    cursors = [b["createTime"] for b in cloud.bodies(const.EP_ALARM_LIST_V2)]
    assert cursors == [9000, 4000]  # stopped: page 2 went past the start


async def test_alarm_type_filter_and_short_page(cloud) -> None:
    cloud.add("POST", HOST + const.EP_ALARM_LIST_V2, payload=ok([alarm("a", 5000), alarm("b", 4000, 106)]))
    client = make_client(cloud, token="tok")
    alarms = await client.get_alarms("dev1", alarm_types=[106], page_count=20)
    assert [a.alarm_id for a in alarms] == ["b"]
    body = cloud.bodies(const.EP_ALARM_LIST_V2)[0]
    assert body["alramTypes"] == [106]
    assert len(cloud.bodies(const.EP_ALARM_LIST_V2)) == 1


async def test_alarm_list_fallback(cloud) -> None:
    cloud.add("POST", HOST + const.EP_ALARM_LIST_V2, status=404, body="not found")
    cloud.add("POST", HOST + const.EP_ALARM_LIST, payload=ok([alarm("x", 5000)]), repeat=True)
    client = make_client(cloud, token="tok")

    assert [a.alarm_id for a in await client.get_alarms("dev1", begin_ms=1000)] == ["x"]
    assert cloud.bodies(const.EP_ALARM_LIST)[0]["beginTime"] == 1000
    # The fallback is remembered.
    await client.get_alarms("dev1")
    assert len(cloud.bodies(const.EP_ALARM_LIST_V2)) == 1


async def test_notify_messages(cloud) -> None:
    sim = {"triggerType": 101, "deviceId": "dev1", "remindMB": 50}
    cloud.add(
        "POST",
        HOST + const.EP_NOTIFY_LIST,
        payload=ok({"list": [{"id": 9, "type": 16, "createTimeStamp": 5000, "body": json.dumps(sim)}, {"x": 1}]}),
    )
    cloud.add("POST", HOST + const.EP_NOTIFY_LIST, payload=ok(None))
    client = make_client(cloud, token="tok")

    messages = await client.get_notify_messages(const.NOTIFY_TYPE_SIM, count=5)

    assert [(m.message_id, m.trigger_type, m.device_id, m.body["remindMB"]) for m in messages] == [
        ("9", 101, "dev1", 50)
    ]
    body = cloud.bodies(const.EP_NOTIFY_LIST)[0]
    assert body["notifyType"] == 16 and body["count"] == 5 and "lastTime" not in body
    assert await client.get_notify_messages(const.NOTIFY_TYPE_SIM) == []


async def test_voltage_key_list_and_fallback(cloud) -> None:
    client = make_client(cloud, token="tok")
    cloud.add(
        "POST",
        HOST + const.EP_STATUS_HISTORY_KEYS,
        payload=ok(
            [
                {"keyIndex": "1.2", "latest": 14100, "latestTs": 100},
                {"keyIndex": "1.3", "latest": 12450, "latestTs": 300},
            ]
        ),
    )
    reading = await client.get_battery_voltage("dev1")
    assert reading is not None
    assert (reading.volts, reading.timestamp_ms, reading.series) == (12.45, 300, "parked")
    body = cloud.bodies(const.EP_STATUS_HISTORY_KEYS)[0]
    assert body["keyIndexList"] == ["1.2", "1.3", "1.4"]
    assert set(body["timeOffset"]) == {"dstOffset", "timezoneOffset"}

    client._voltage_key_list = None
    cloud.add("POST", HOST + const.EP_STATUS_HISTORY_KEYS, payload=fail(501600, "illegal parameter"))
    cloud.add("POST", HOST + const.EP_STATUS_HISTORY, payload=ok([]))
    cloud.add("POST", HOST + const.EP_STATUS_HISTORY, payload=ok([]))
    cloud.add("POST", HOST + const.EP_STATUS_HISTORY, payload=ok([{"latest": 11900, "latestTs": 50}]))
    reading = await client.get_battery_voltage("dev1")
    assert reading is not None and (reading.volts, reading.series) == (11.9, "off")
    assert [b["keyIndex"] for b in cloud.bodies(const.EP_STATUS_HISTORY)] == ["1.2", "1.3", "1.4"]


async def test_server_host_from_conf_file(cloud) -> None:
    conf_url = "https://conf.example/app_config"
    cloud.add("POST", HOST + const.EP_LOGIN, payload=ok({"token": "tok", "confFileUrl": conf_url}))
    document = json.dumps({"server": {"host": "https://us-api.70mai.com/", "backup-host": "x"}})
    cloud.add("GET", conf_url, body="0" * 32 + document)
    client = make_client(cloud)
    await client.login()
    assert await client.get_server_host() == "https://us-api.70mai.com"


async def test_lost_mode_quota(cloud) -> None:
    client = make_client(cloud, token="tok")
    cloud.add("POST", HOST + const.EP_LOST_ON, payload=ok({"lost": True, "remainingCount": 4}))
    status = await client.set_lost_mode("dev1", True)
    assert status.lost and status.remaining_count == 4
    cloud.add("POST", HOST + const.EP_LOST_ON, payload=ok({"lost": False, "remainingCount": -1}))
    with pytest.raises(MaiApiError, match="tracking limit"):
        await client.set_lost_mode("dev1", True)


async def test_download_atomic(cloud, tmp_path) -> None:
    client = make_client(cloud, token="tok")
    cloud.add("GET", "https://cdn.example/v.mp4", body=b"\x00\x01" * 1000)
    dest = tmp_path / "v.mp4"
    assert await client.download("https://cdn.example/v.mp4", str(dest)) == 2000
    assert dest.read_bytes() == b"\x00\x01" * 1000
    assert not (tmp_path / "v.mp4.part").exists()


def test_find_user_id() -> None:
    from custom_components.seventymai.api.client import _find_user_id

    assert _find_user_id({"userID": "123"}) == 123
    assert _find_user_id({"user": {"userId": 7}}) == 7
    assert _find_user_id({"nickName": "x"}) is None
    assert _find_user_id(None) is None

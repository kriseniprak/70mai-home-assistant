"""From the connection thread to the viewers."""

from __future__ import annotations

import asyncio
from contextlib import aclosing

import pytest

from custom_components.seventymai.p2p import DashcamError, Frame, LiveFeed, LiveStopped, feed as feed_module

from .fake_connection import DELTA, KEY, FakeConnection


@pytest.fixture(autouse=True)
def _reset() -> None:
    FakeConnection.reset()


def _feed() -> tuple[LiveFeed, FakeConnection]:
    conn = FakeConnection("UID", "token", "eu")
    return LiveFeed(conn, "rear"), conn


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def test_viewers_start_from_the_key_frame() -> None:
    feed, conn = _feed()
    await feed.start()
    assert feed.streaming and feed.codec == "h264" and conn.camera == "rear"
    await _until(lambda: len(feed._gop) == 2)
    async with aclosing(feed.frames()) as early:
        assert [await anext(early), await anext(early)] == [KEY, DELTA]
        assert feed.viewers == 1
        conn.video.put(Frame(KEY + b"2", True, "h264", 3))
        assert await anext(early) == KEY + b"2"
        async with aclosing(feed.frames()) as late:
            assert await anext(late) == KEY + b"2"
            assert feed.viewers == 2
    assert feed.viewers == 0
    await feed.stop()
    assert conn.closed and not conn.aborted.is_set()  # ended in order


async def test_slow_viewer_skips_to_a_key_frame(monkeypatch) -> None:
    monkeypatch.setattr(feed_module, "MAX_BACKLOG", 5)
    feed, _conn = _feed()
    await feed.start()
    await _until(lambda: len(feed._gop) == 2)
    async with aclosing(feed.frames()) as frames:
        assert await anext(frames) == KEY
        for number in range(8):
            feed._publish(Frame(b"%d" % number, False, "h264", number))
        feed._publish(Frame(KEY + b"2", True, "h264", 9))
        feed._publish(Frame(b"last", False, "h264", 10))
        assert [await anext(frames), await anext(frames)] == [KEY + b"2", b"last"]
    await feed.stop()


async def test_end_of_the_session_reaches_the_viewers() -> None:
    feed, conn = _feed()
    await feed.start()
    async with aclosing(feed.frames()) as frames:
        assert await anext(frames) == KEY
        conn.video.put(None)
        async with asyncio.timeout(5):
            async for _data in frames:
                pass
    assert feed.ended.is_set() and not feed.streaming
    assert feed.error == "the dashcam closed the session"
    assert [data async for data in feed.frames()] == []
    await feed.stop()


async def test_failed_start() -> None:
    FakeConnection.fail_with = "the dashcam does not answer"
    feed, conn = _feed()
    with pytest.raises(DashcamError, match="does not answer"):
        await feed.start()
    assert conn.closed


async def test_stop_while_starting() -> None:
    FakeConnection.hang = True
    feed, conn = _feed()
    start = asyncio.create_task(feed.start())
    await asyncio.sleep(0.02)
    await feed.stop()
    with pytest.raises(LiveStopped):
        await start
    assert conn.closed


@pytest.mark.parametrize("cancel", [True, False])
async def test_abandoned_start_closes_the_connection(monkeypatch, cancel: bool) -> None:
    FakeConnection.hang = True
    monkeypatch.setattr(feed_module, "START_TIMEOUT", 5 if cancel else 0.05)
    feed, conn = _feed()
    start = asyncio.create_task(feed.start())
    await asyncio.sleep(0.02)
    if cancel:
        start.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else DashcamError):
        await start
    await _until(lambda: conn.closed)
    await feed.stop()

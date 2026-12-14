"""Archive folder checks for network shares."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from custom_components.seventymai import media
from custom_components.seventymai.media import AlarmMediaArchive, on_mounted_share


@pytest.fixture
def media_root(tmp_path: Path) -> Path:
    root = tmp_path / "media"
    (root / "nas").mkdir(parents=True)
    return root


def _mounts(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    mounted = {str(p) for p in paths}
    monkeypatch.setattr(media.os.path, "ismount", lambda p: str(p) in mounted)


def test_share_mounted(media_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _mounts(monkeypatch, media_root, media_root / "nas")
    assert on_mounted_share(str(media_root / "nas"), [str(media_root)])


def test_subfolder_of_mounted_share(media_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (media_root / "nas" / "70mai").mkdir()
    _mounts(monkeypatch, media_root / "nas")
    assert on_mounted_share(str(media_root / "nas" / "70mai"), [str(media_root)])


def test_left_over_mount_point_is_not_a_share(media_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The media folder itself is a mount point in the container: it must not count.
    _mounts(monkeypatch, media_root)
    assert not on_mounted_share(str(media_root / "nas"), [str(media_root)])


def test_missing_folder(media_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _mounts(monkeypatch, media_root / "gone")
    assert not on_mounted_share(str(media_root / "gone"), [str(media_root)])


async def test_archive_waits_for_the_share(
    hass, media_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hass.config.media_dirs = {"local": str(media_root)}
    archive = AlarmMediaArchive(hass, str(media_root / "nas"), 30, require_mount=True)
    _mounts(monkeypatch, media_root)
    with caplog.at_level(logging.WARNING):
        assert not await archive.async_ready()
        assert not await archive.async_ready()
    assert caplog.text.count("not on a mounted network share") == 1

    _mounts(monkeypatch, media_root, media_root / "nas")
    assert await archive.async_ready()


async def test_count_archived_files(hass, tmp_path: Path) -> None:
    day = tmp_path / "my_car" / "2026-12-09"
    day.mkdir(parents=True)
    for name in ("a_front_video.mp4", "a_cover.jpg", "a.json", "b_internal_video.MP4"):
        (day / name).write_bytes(b"x")
    archive = AlarmMediaArchive(hass, str(tmp_path), 30)
    assert await archive.async_count_files("My car") == 3
    assert await archive.async_count_files("Other car") == 0


async def test_pictures_in_their_own_folder(hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from custom_components.seventymai.api.models import Alarm

    alarm = Alarm.from_json(
        {"id": 7, "alramType": 101, "createTimestamp": int(datetime(2026, 12, 9, 10, 0, tzinfo=UTC).timestamp() * 1000)}
    )
    items = [
        media.MediaItem("front_video", "https://x/v.mp4", True),
        media.MediaItem("front_video_cover", "https://x/c.jpg", False),
    ]

    async def fake_collect(client, alarm, *, include_videos):
        return items

    class Client:
        async def download(self, url: str, path: str) -> int:
            Path(path).write_bytes(b"data")
            return 4

    monkeypatch.setattr(media, "async_collect_media", fake_collect)
    videos, pictures = tmp_path / "video", tmp_path / "foto"
    archive = AlarmMediaArchive(hass, str(videos), 30, image_dir=str(pictures))
    written = await archive.async_save(Client(), "My car", alarm, include_videos=True, already_saved=set())

    assert Path(written["front_video"]).parent.parent.parent == videos
    assert Path(written["front_video_cover"]).parent.parent.parent == pictures
    assert len(list(videos.rglob("*.json"))) == 1
    assert len(list(pictures.rglob("*.json"))) == 1
    assert await archive.async_count_files("My car") == 2
    assert archive.folders == [str(videos), str(pictures)]
    # After a restart the files of an alarm are found again on disk.
    assert await archive.async_find_files("My car", alarm) == written


async def test_local_archive_needs_no_mount(hass, tmp_path: Path) -> None:
    archive = AlarmMediaArchive(hass, os.fspath(tmp_path / "local"), 30)
    assert await archive.async_ready()


def _fake_ffmpeg(monkeypatch: pytest.MonkeyPatch, codec: str, result: int | None = 0) -> list[list[str]]:
    """Pretend ffmpeg is installed; the probe reports ``codec``."""
    calls: list[list[str]] = []

    async def fake_run(cmd: list[str], timeout: float) -> tuple[int | None, str]:
        calls.append(cmd)
        if len(calls) == 1:
            return 1, f"  Stream #0:0[0x1](und): Video: {codec} (Main) (hvc1 / 0x31637668), yuv420p, 1920x1080"
        if result == 0:
            Path(cmd[-1]).write_bytes(b"h264")
        return result, ""

    monkeypatch.setattr(media.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media, "_async_run", fake_run)
    return calls


async def test_hevc_video_is_converted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "cabin.mp4"
    video.write_bytes(b"hevc")
    calls = _fake_ffmpeg(monkeypatch, "hevc")
    assert await media.async_make_playable(str(video))
    assert video.read_bytes() == b"h264"
    assert "libx264" in calls[1]
    assert not (tmp_path / "cabin.mp4.part").exists()


async def test_h264_video_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "front.mp4"
    video.write_bytes(b"h264")
    calls = _fake_ffmpeg(monkeypatch, "h264")
    assert not await media.async_make_playable(str(video))
    assert len(calls) == 1
    assert video.read_bytes() == b"h264"


async def test_failed_conversion_keeps_the_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "cabin.mp4"
    video.write_bytes(b"hevc")
    _fake_ffmpeg(monkeypatch, "hevc", result=None)
    assert not await media.async_make_playable(str(video))
    assert video.read_bytes() == b"hevc"
    assert not (tmp_path / "cabin.mp4.part").exists()


async def test_no_ffmpeg_no_conversion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "cabin.mp4"
    video.write_bytes(b"hevc")
    monkeypatch.setattr(media.shutil, "which", lambda name: None)
    assert not await media.async_make_playable(str(video))

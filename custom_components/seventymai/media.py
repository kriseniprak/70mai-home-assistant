"""Local archive of the alarm-center media (pictures and videos).

Files are written below the Home Assistant media folder so they show up in
the Media Browser ("My media"), organised as::

    <media_dir>/<device>/<YYYY-MM-DD>/<HH-MM-SS>_<type>_<alarm id>_<key>.<ext>

next to a ``.json`` sidecar with the alarm metadata. Pictures can be kept
in a separate folder with the same layout (``image_dir``).
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util, slugify

from .api import MaiError
from .api.models import Alarm
from .const import DEFAULT_MEDIA_SUBDIR, alarm_type_name

if TYPE_CHECKING:
    from .api import MaiClient

_LOGGER = logging.getLogger(__name__)

_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VIDEO_EXT = (".mp4", ".mov", ".ts", ".h264", ".h265", ".avi")
_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
_VIDEO_STREAM = re.compile(r"Stream #\S+.*?: Video: (\w+)")
_TRANSCODE_TIMEOUT = 600


async def _async_run(cmd: list[str], timeout: float) -> tuple[int | None, str]:
    """Run a command, returning its exit code (None on timeout) and stderr."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None, ""
    return proc.returncode, stderr.decode(errors="replace")


async def async_make_playable(path: str) -> bool:
    """Re-encode an H.265 video as H.264 so that every browser can play it.

    The dashcam uploads the cabin camera in H.265 (the cloud calls it h264),
    which most desktop browsers cannot decode. Returns True when ``path`` was
    replaced by the converted file; on any failure the original stays.
    """
    if not (ffmpeg := shutil.which("ffmpeg")):
        return False
    _, info = await _async_run([ffmpeg, "-hide_banner", "-nostdin", "-i", path], 60)
    match = _VIDEO_STREAM.search(info)
    if not match or match.group(1) != "hevc":
        return False
    tmp = f"{path}.part"
    # One thread: Home Assistant often runs on a small machine.
    code, error = await _async_run(
        [
            *(ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-threads", "1", "-i", path),
            *("-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21"),
            *("-pix_fmt", "yuv420p", "-threads", "1", "-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", tmp),
        ],
        _TRANSCODE_TIMEOUT,
    )
    if code != 0:
        _LOGGER.warning("Cannot convert %s to H.264: %s", os.path.basename(path), error.strip() or "timeout")
        await asyncio.get_running_loop().run_in_executor(None, _remove_quietly, tmp)
        return False
    await asyncio.get_running_loop().run_in_executor(None, os.replace, tmp, path)
    _LOGGER.debug("Converted %s from H.265 to H.264", os.path.basename(path))
    return True


def default_media_dir(hass: HomeAssistant) -> str:
    """``<first media folder>/70mai`` (``/media/70mai`` on HA OS)."""
    media_dirs = hass.config.media_dirs or {}
    base = media_dirs.get("local") or next(iter(media_dirs.values()), None) or hass.config.path("media")
    return os.path.join(base, DEFAULT_MEDIA_SUBDIR)


def media_source_uri(hass: HomeAssistant, path: str) -> str | None:
    """``media-source://`` URI of a file inside one of the media folders."""
    for name, base in (hass.config.media_dirs or {}).items():
        try:
            rel = Path(path).resolve().relative_to(Path(base).resolve())
        except ValueError:
            continue
        return f"media-source://media_source/{name}/{rel.as_posix()}"
    return None


def media_url_path(hass: HomeAssistant, path: str) -> str | None:
    """``/media/<folder>/<path>`` URL of a file inside one of the media folders.

    Home Assistant serves it to signed-in clients, the companion app included.
    The paths are compared as text, because resolving them would touch a
    network share from the event loop.
    """
    target = os.path.normpath(path)
    for name, base in (hass.config.media_dirs or {}).items():
        root = os.path.normpath(base)
        try:
            inside = os.path.commonpath([os.path.normcase(root), os.path.normcase(target)]) == os.path.normcase(root)
        except ValueError:  # another drive
            continue
        if inside and target != root:
            return f"/media/{name}/{quote(os.path.relpath(target, root).replace(os.sep, '/'))}"
    return None


@dataclass(slots=True)
class MediaItem:
    """One downloadable resource of an alarm."""

    key: str
    url: str
    is_video: bool
    name_hint: str | None = None

    def extension(self) -> str:
        for candidate in (self.name_hint or "", urlparse(self.url).path):
            ext = os.path.splitext(candidate)[1].lower()
            if ext in _VIDEO_EXT or ext in _IMAGE_EXT:
                return ".jpg" if ext == ".jpeg" else ext
        return ".mp4" if self.is_video else ".jpg"


def _safe_key(key: str) -> str:
    return slugify(key) or "file"


async def async_collect_media(client: MaiClient, alarm: Alarm, *, include_videos: bool) -> list[MediaItem]:
    """Resolve every media resource of an alarm to a download URL."""
    items: list[MediaItem] = []
    if alarm.picture_url:
        items.append(MediaItem("picture", alarm.picture_url, False))
    if alarm.cover_url:
        items.append(MediaItem("cover", alarm.cover_url, False))
    if alarm.video_url and include_videos:
        items.append(MediaItem("video", alarm.video_url, True))
    if alarm.attachments:
        try:
            files = await client.get_file_details([a.file_id for a in alarm.attachments])
        except MaiError as err:
            _LOGGER.debug("Cannot resolve attachments of alarm %s: %s", alarm.alarm_id, err)
            files = []
        keys = {a.file_id: a.key for a in alarm.attachments}
        for cloud_file in files:
            key = keys.get(cloud_file.file_id, cloud_file.file_id)
            is_video = cloud_file.file_type == 1 or "video" in key or bool(cloud_file.video_codec)
            if cloud_file.main_url and (include_videos or not is_video):
                items.append(MediaItem(key, cloud_file.main_url, is_video, cloud_file.file_name))
            if cloud_file.cover_url:
                items.append(MediaItem(f"{key}_cover", cloud_file.cover_url, False))
    # Remove duplicated URLs (the same file can be referenced twice).
    seen: set[str] = set()
    unique: list[MediaItem] = []
    for item in items:
        base_url = item.url.split("?", 1)[0]
        if base_url not in seen:
            seen.add(base_url)
            unique.append(item)
    return unique


class AlarmMediaArchive:
    """Downloads alarm media into the media folder.

    Videos go below ``base_dir``; pictures (photos and video covers) below
    ``image_dir`` when it is set, otherwise next to the videos. Each folder
    that receives files of an alarm gets its own ``.json`` sidecar.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        base_dir: str,
        retention_days: int,
        *,
        require_mount: bool = False,
        image_dir: str | None = None,
    ) -> None:
        self.hass = hass
        self.base_dir = base_dir
        self.image_dir = image_dir or base_dir
        self.retention_days = retention_days
        # With a network share, writing while it is not mounted would silently
        # fill the local disk instead: skip the downloads until it is back.
        self.require_mount = require_mount
        self._unavailable: set[str] = set()

    @property
    def folders(self) -> list[str]:
        """Archive root folders (one, or two when pictures are kept apart)."""
        return [self.base_dir] if self.image_dir == self.base_dir else [self.base_dir, self.image_dir]

    async def async_ready(self) -> bool:
        """Whether files can be written to every archive folder now."""
        if not self.require_mount:
            return True
        roots = [str(p) for p in (self.hass.config.media_dirs or {}).values()]
        ready = True
        for folder in self.folders:
            mounted = await self.hass.async_add_executor_job(on_mounted_share, folder, roots)
            if not mounted and folder not in self._unavailable:
                _LOGGER.warning("Alarm media not archived: %s is not on a mounted network share", folder)
                self._unavailable.add(folder)
            elif mounted and folder in self._unavailable:
                _LOGGER.info("Network share %s available again, archiving alarm media", folder)
                self._unavailable.discard(folder)
            ready = ready and mounted
        return ready

    def alarm_paths(self, device_name: str, alarm: Alarm, *, picture: bool = False) -> tuple[str, str]:
        """Directory and file-name prefix of an alarm."""
        when = dt_util.as_local(alarm.happened or dt_util.utcnow())
        root = self.image_dir if picture else self.base_dir
        directory = os.path.join(root, slugify(device_name) or "dashcam", when.strftime("%Y-%m-%d"))
        prefix = f"{when.strftime('%H-%M-%S')}_{alarm_type_name(alarm.alarm_type)}_{alarm.alarm_id}"
        return directory, prefix

    async def async_save(
        self,
        client: MaiClient,
        device_name: str,
        alarm: Alarm,
        *,
        include_videos: bool,
        already_saved: set[str],
    ) -> dict[str, str]:
        """Download the media of ``alarm`` not saved yet.

        Returns ``{key: path}`` of the files written by this call.
        """
        items = list(await async_collect_media(client, alarm, include_videos=include_videos))
        items = [i for i in items if i.key not in already_saved]
        if not items:
            return {}
        written: dict[str, str] = {}
        by_directory: dict[str, dict[str, str]] = {}
        for item in items:
            directory, prefix = self.alarm_paths(device_name, alarm, picture=not item.is_video)
            await self.hass.async_add_executor_job(_makedirs, directory)
            path = os.path.join(directory, f"{prefix}_{_safe_key(item.key)}{item.extension()}")
            try:
                size = await client.download(item.url, path)
            except MaiError as err:
                _LOGGER.warning("Download of %s for alarm %s failed: %s", item.key, alarm.alarm_id, err)
                continue
            if size == 0:
                await self.hass.async_add_executor_job(_remove_quietly, path)
                continue
            if item.is_video:
                await async_make_playable(path)
            written[item.key] = path
            by_directory.setdefault(directory, {})[item.key] = path
        for directory, files in by_directory.items():
            _, prefix = self.alarm_paths(device_name, alarm)
            await self.hass.async_add_executor_job(
                _write_sidecar, os.path.join(directory, f"{prefix}.json"), device_name, alarm, files
            )
        return written

    async def async_find_files(self, device_name: str, alarm: Alarm) -> dict[str, str]:
        """``{key: path}`` of the files already archived for ``alarm``."""
        found: dict[str, str] = {}
        for picture in (False, True) if len(self.folders) > 1 else (False,):
            directory, prefix = self.alarm_paths(device_name, alarm, picture=picture)
            found.update(await self.hass.async_add_executor_job(_find_alarm_files, directory, prefix))
        return found

    async def async_count_files(self, device_name: str) -> int:
        """Number of pictures and videos archived for a device."""
        total = 0
        for folder in self.folders:
            directory = os.path.join(folder, slugify(device_name) or "dashcam")
            total += await self.hass.async_add_executor_job(_count_media, directory)
        return total

    async def async_cleanup(self) -> int:
        """Remove day folders older than the retention period."""
        if self.retention_days <= 0:
            return 0
        limit = dt_util.now().date() - timedelta(days=self.retention_days)
        removed = 0
        for folder in self.folders:
            removed += await self.hass.async_add_executor_job(_cleanup, folder, limit)
        return removed


def on_mounted_share(path: str, media_roots: list[str]) -> bool:
    """Whether ``path`` exists and lives on a file system mounted below a media folder.

    The media folders themselves (``/media``) are mount points inside the
    Home Assistant container, so only the directories strictly below them
    count: a share mounted at ``/media/<name>`` makes that directory one.
    """
    target = Path(path)
    if not target.is_dir():
        return False
    stop: set[Path] = {Path("/")}
    for root in media_roots:
        root_path = Path(root)
        if target == root_path or root_path in target.parents:
            stop.add(root_path)
    for candidate in (target, *target.parents):
        if candidate in stop:
            return False
        if os.path.ismount(candidate):
            return True
    return False


def _find_alarm_files(directory: str, prefix: str) -> dict[str, str]:
    found: dict[str, str] = {}
    if not os.path.isdir(directory):
        return found
    start = f"{prefix}_"
    for entry in os.scandir(directory):
        stem, ext = os.path.splitext(entry.name)
        if entry.is_file() and stem.startswith(start) and ext.lower() in (*_VIDEO_EXT, *_IMAGE_EXT):
            found[stem[len(start) :]] = entry.path
    return found


def _count_media(directory: str) -> int:
    count = 0
    for _root, _dirs, files in os.walk(directory):
        count += sum(1 for name in files if os.path.splitext(name)[1].lower() in (*_VIDEO_EXT, *_IMAGE_EXT))
    return count


def _makedirs(directory: str) -> None:
    os.makedirs(directory, exist_ok=True)


def _remove_quietly(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _write_sidecar(path: str, device_name: str, alarm: Alarm, written: dict[str, str]) -> None:
    previous: dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as handle:
                previous = json.load(handle)
        except (OSError, ValueError):
            previous = {}
    files = dict(previous.get("files", {}))
    files.update({key: os.path.basename(p) for key, p in written.items()})
    document = {
        "device": device_name,
        "alarm_id": alarm.alarm_id,
        "type": alarm.alarm_type,
        "type_name": alarm_type_name(alarm.alarm_type),
        "time": alarm.happened.isoformat() if alarm.happened else None,
        "latitude": alarm.latitude,
        "longitude": alarm.longitude,
        "files": files,
        "raw": {k: v for k, v in alarm.raw.items() if not str(k).lower().endswith("url")},
    }
    tmp = f"{path}.part"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


def _cleanup(base_dir: str, limit: date) -> int:
    removed = 0
    if not os.path.isdir(base_dir):
        return 0
    for device_dir in os.scandir(base_dir):
        if not device_dir.is_dir():
            continue
        for day_dir in os.scandir(device_dir.path):
            if not day_dir.is_dir() or not _DATE_DIR.match(day_dir.name):
                continue
            try:
                day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < limit:
                shutil.rmtree(day_dir.path, ignore_errors=True)
                removed += 1
    return removed

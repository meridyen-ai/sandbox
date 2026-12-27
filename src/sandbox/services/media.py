"""
Conversions of stored files for the in-app viewer, off the event loop.

A video whose codec a browser cannot play is transcoded once into a cache:
requests for the same video share the one run, only a few runs go at once, the
file appears under its final name only when complete, and the oldest entries
are removed past the size limit.

Settings: ``SANDBOX_VIDEO_TRANSCODE_CONCURRENCY`` (1),
``SANDBOX_DOC_CONVERSION_CONCURRENCY`` (2), ``SANDBOX_VIDEO_CACHE_MB`` (2048),
``SANDBOX_VIDEO_CACHE_DIR`` (/tmp/sandbox_video_cache).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from sandbox.core.env import env_int
from sandbox.core.logging import get_logger

logger = get_logger(__name__)

_TRANSCODE_TIMEOUT_S = 600
_PROBE_TIMEOUT_S = 10
_STALE_PARTIAL_S = 3600

# Per event loop: (loop, name) -> gate, and the transcodes under way.
_gates: dict[tuple[int, str], asyncio.Semaphore] = {}
_running: dict[tuple[int, str], asyncio.Task] = {}


def _gate(name: str, setting: str, default: int) -> asyncio.Semaphore:
    key = (id(asyncio.get_running_loop()), name)
    if key not in _gates:
        _gates[key] = asyncio.Semaphore(env_int(setting, default))
    return _gates[key]


async def convert_document(fn: Callable[..., Any], *args: Any) -> Any:
    """``fn(*args)`` on a worker thread, a few at once."""
    async with _gate("document", "SANDBOX_DOC_CONVERSION_CONCURRENCY", 2):
        return await asyncio.to_thread(fn, *args)


def _video_codecs(path: Path) -> tuple[str, str]:
    """(video codec, audio codec) by ffprobe; empty strings on failure."""
    codecs = []
    try:
        for stream in ("v:0", "a:0"):
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", stream,
                 "-show_entries", "stream=codec_name",
                 "-of", "default=nokey=1:noprint_wrappers=1", str(path)],
                capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S,
            )
            codecs.append(result.stdout.strip())
    except Exception:  # noqa: BLE001 - treated as unplayable
        return "", ""
    return codecs[0], codecs[1]


def _cache_dir() -> Path:
    return Path(os.environ.get("SANDBOX_VIDEO_CACHE_DIR", "/tmp/sandbox_video_cache"))


def _trim_cache(keep: Path) -> None:
    """Remove the longest unused videos until the cache fits its limit."""
    limit = env_int("SANDBOX_VIDEO_CACHE_MB", 2048, minimum=0) * 1024 * 1024
    entries = []
    for path in keep.parent.glob("*.mp4"):
        try:
            stat = path.stat()
        except OSError:
            continue
        if path.name.endswith(".part.mp4"):
            if time.time() - stat.st_mtime > _STALE_PARTIAL_S:
                path.unlink(missing_ok=True)
            continue
        entries.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in entries)
    for _, size, path in sorted(entries):
        if total <= limit:
            return
        if path != keep:
            path.unlink(missing_ok=True)
            total -= size


def _transcode(source: Path, target: Path) -> Path:
    """H.264 + AAC copy of ``source``; ``source`` itself when that fails."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.stem}.{uuid.uuid4().hex[:8]}.part.mp4")
    logger.info("transcoding_video", source=str(source), target=str(target))
    try:
        subprocess.run(
            ["ffmpeg", "-i", str(source),
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
             "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart",
             "-y", str(partial)],
            capture_output=True, check=True, timeout=_TRANSCODE_TIMEOUT_S,
        )
        os.replace(partial, target)
    except subprocess.TimeoutExpired:
        logger.error("video_transcode_timeout", source=str(source))
        return source
    except subprocess.CalledProcessError as e:
        logger.error("video_transcode_failed", error=str(e.stderr[:500]) if e.stderr else "unknown")
        return source
    finally:
        partial.unlink(missing_ok=True)
    _trim_cache(target)
    return target


async def playable_video(source: Path) -> Path:
    """``source`` if a browser can play it, else its cached transcode."""
    vcodec, acodec = await asyncio.to_thread(_video_codecs, source)
    # H.264 and VP8/VP9/AV1 are browser-safe; others need transcoding
    if vcodec in ("h264", "vp8", "vp9", "av1") and acodec in ("aac", "mp3", "opus", "vorbis", ""):
        return source

    key = hashlib.md5(f"{source}:{source.stat().st_mtime}".encode()).hexdigest()
    target = _cache_dir() / f"{key}.mp4"
    if target.exists():
        os.utime(target)  # used again: among the last to be removed
        return target

    flight = (id(asyncio.get_running_loop()), str(target))
    task = _running.get(flight)
    if task is None:
        logger.info("video_needs_transcoding", vcodec=vcodec, acodec=acodec)

        async def _run() -> Path:
            async with _gate("video", "SANDBOX_VIDEO_TRANSCODE_CONCURRENCY", 1):
                return await asyncio.to_thread(_transcode, source, target)

        task = _running[flight] = asyncio.create_task(_run())
        task.add_done_callback(lambda _: _running.pop(flight, None))
    # A caller that gives up does not stop the run the others wait for.
    return await asyncio.shield(task)

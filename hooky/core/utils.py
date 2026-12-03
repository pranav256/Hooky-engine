"""Small media helpers shared by highlight selection, subtitles, and cutting."""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from ..config import CLIP_HEIGHT, CLIP_WIDTH


def _probe_key(path: Path) -> tuple[str, int, int]:
    """Return a cache key that changes when a media file is replaced."""
    resolved = path.resolve()
    stat = resolved.stat()
    return str(resolved), stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=256)
def _probe_media_cached(path: str, _mtime_ns: int, _size: int) -> dict:
    """Read duration and stream types once for each file revision."""
    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=index,codec_type,start_time,duration,width,height", "-of", "json", path,
    ], capture_output=True, text=True, check=True, timeout=30)
    return json.loads(result.stdout)


def probe_media(path: Path) -> dict:
    """Read container and stream metadata, cached per file revision."""
    return _probe_media_cached(*_probe_key(path))


@lru_cache(maxsize=256)
def _stream_durations_cached(path: str, mtime_ns: int, size: int) -> dict[str, float]:
    durations = {}
    for stream in _probe_media_cached(path, mtime_ns, size).get("streams", []):
        kind = stream.get("codec_type")
        if kind not in {"video", "audio"} or kind in durations:
            continue
        value = stream.get("duration")
        if value in {None, "N/A"}:
            # WebM/MKV often omit stream durations; inspect packets without buffering them in memory.
            first, last = math.inf, -math.inf
            with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as packets:
                subprocess.run([
                    "ffprobe", "-v", "error", "-select_streams", "v:0" if kind == "video" else "a:0",
                    "-show_entries", "packet=pts_time,duration_time", "-of", "compact=p=0:nk=0", path,
                ], stdout=packets, stderr=subprocess.PIPE, text=True, check=True, timeout=30)
                packets.seek(0)
                for line in packets:
                    fields = dict(item.split("=", 1) for item in line.strip().split("|") if "=" in item)
                    if fields.get("pts_time") in {None, "N/A"}:
                        continue
                    start = float(fields["pts_time"])
                    length = float(fields.get("duration_time", "0").replace("N/A", "0"))
                    if not math.isfinite(start) or not math.isfinite(length) or length < 0:
                        raise ValueError(f"Invalid {kind} packet timing.")
                    first, last = min(first, start), max(last, start + length)
            value = last - first
        duration = float(value)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError(f"Could not verify {kind} stream duration.")
        durations[kind] = duration
    return durations


def get_stream_durations(path: Path) -> dict[str, float]:
    """Return the time coverage of the first video/audio tracks used by our encoders."""
    return _stream_durations_cached(*_probe_key(path))


def get_duration(path: Path) -> float:
    """Return video duration using ffprobe, cached per file revision."""
    return float(_probe_media_cached(*_probe_key(path))["format"]["duration"])


def format_timestamp(seconds: float) -> str:
    """Format seconds as H:MM:SS or M:SS string."""
    seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def validate_video_url(url: str) -> bool:
    """Validate that a URL has an http(s) scheme, a host, and no leading option flags."""
    if not isinstance(url, str):
        return False
    trimmed = url.strip()
    if not trimmed or trimmed.startswith("-"):
        return False
    from urllib.parse import urlparse
    try:
        parsed = urlparse(trimmed)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except Exception:
        return False


def clamp(value: float, low: float, high: float) -> float:
    """Clamp a number to the inclusive interval [low, high]."""
    return max(low, min(high, value))


def has_audio(path: Path) -> bool:
    """Return whether the video has at least one audio stream."""
    try:
        metadata = _probe_media_cached(*_probe_key(path))
    except subprocess.CalledProcessError:
        return False
    return any(stream.get("codec_type") == "audio" for stream in metadata.get("streams", []))


def safe_duration_clamp(start: float, end: float, total: float) -> tuple[float, float]:
    """Ensure a (start, end) window is inside the video bounds and valid."""
    start = clamp(start, 0.0, max(0.0, total - 0.5))
    end = clamp(end, start + 0.5, total)
    return start, end


def vertical_crop_filter(framing: str = "center", background_height: int = 0,
                         crop_x: float = 0.5, crop_y: float = 0.5) -> str:
    """Fit or center-crop a source onto the 1080x1920 Instagram canvas.

    ``fit`` is the safe selective smart-framing mode: it preserves the entire
    source with a blurred duplicate behind it, avoiding accidental loss of a
    speaker, slide, or two-person conversation. ``center`` remains the clean
    default for close-up/portrait material.
    """
    if framing == "fit":
        if background_height:
            height = max(2, int(background_height) // 2 * 2)
            width = max(2, round(CLIP_WIDTH * height / CLIP_HEIGHT) // 2 * 2)
            background = (
                f"[a]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},gblur=sigma=12,eq=brightness=-0.10,"
                f"scale={CLIP_WIDTH}:{CLIP_HEIGHT}[bg];")
        else:
            background = (
                f"[a]scale={CLIP_WIDTH}:{CLIP_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={CLIP_WIDTH}:{CLIP_HEIGHT},gblur=sigma=24,eq=brightness=-0.10[bg];")
        return (
            f"split[a][b];"
            + background +
            f"[b]scale={CLIP_WIDTH}:{CLIP_HEIGHT}:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2"
        )
    if (type(crop_x) not in {int, float} or type(crop_y) not in {int, float}
            or not math.isfinite(crop_x) or not math.isfinite(crop_y)
            or not 0 <= crop_x <= 1 or not 0 <= crop_y <= 1):
        raise ValueError("Crop positions must be finite numbers between 0 and 1.")
    if framing == "pad":
        return (f"scale={CLIP_WIDTH}:{CLIP_HEIGHT}:force_original_aspect_ratio=decrease,"
                f"pad={CLIP_WIDTH}:{CLIP_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black")
    return (
        f"scale={CLIP_WIDTH}:{CLIP_HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={CLIP_WIDTH}:{CLIP_HEIGHT}" +
        (f":(iw-ow)*{crop_x:.6f}:(ih-oh)*{crop_y:.6f}" if (crop_x, crop_y) != (0.5, 0.5) else "")
    )


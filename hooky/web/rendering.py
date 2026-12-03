"""The selective download/subtitle/render path shared by clip export and make."""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
import subprocess
import sys
from pathlib import Path

from hooky.config import OUTPUT_DIR
from hooky.core.cutter import IncompleteRenderError, cut_clip
from hooky.core.downloader import _format_string, _pick_height, yt_dlp_auth_args
from hooky.core.source_text import caption_words, apply_caption_edits
from hooky.core.subtitles import build_ass
from hooky.core.utils import format_timestamp
from hooky.web.analyzer import extract_youtube_id, prepare_source, extract_ranked_scenes, _caption_cues
from hooky.web.sources import local_source, probe_video


def sanitize_folder_name(name: str, fallback: str = "video_reels") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', '', str(name))
    return re.sub(r"\s+", " ", cleaned).strip(". ")[:60].rstrip(". ") or fallback


async def render_clip(payload: dict, job: dict, cache: Path, cues: list[dict] | None = None) -> str:
    url, start, end = payload["url"], payload["start"], payload["end"]
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("Invalid selected clip timestamps.")
    style, framing = payload["style"], payload["framing"]
    title = payload.get("title") or "Hooky Reel"
    source_title = payload.get("video_title") or payload.get("source_title")
    if cues is None:
        metadata, cues = await prepare_source(url, cache, job)
        source_title = source_title or metadata.get("title", "Video")
        payload = {**payload, "source_duration": metadata.get("duration")}
    if payload.get("source_duration") and end > payload["source_duration"] + 0.05:
        raise ValueError("Clip end exceeds the source duration. Adjust its timing.")
    source_title = source_title or "Video"
    if payload.get("caption_edits"):
        cues = apply_caption_edits(cues, payload["caption_edits"])
    clean_name = re.sub(r"[^\w-]", "_", title.lower())[:32].strip("_") or "clip"
    identity = hashlib.sha256(f"{url}:{start}:{end}".encode()).hexdigest()[:16]
    downloaded_start = math.floor(start)
    snippet = cache / f"snippet_{identity}.mp4"
    cache.mkdir(parents=True, exist_ok=True)
    is_local = url.startswith("local:")
    if is_local:
        snippet = local_source(url)
        downloaded_start = 0
    relative = [{"start": max(0.0, cue["start"] - start), "end": min(end - start, cue["end"] - start), "text": cue["text"]}
                for cue in cues if cue["end"] > start and cue["start"] < end]
    ass_path = None
    if relative:
        words = caption_words(relative)
        if words:
            ass_path = cache / f"subs_{identity}_{style}.ass"
            ass_path.write_text(build_ass(words, clip_start=0, clip_end=end - start, style_name=style,
                                          **({"width": 360, "height": 640} if payload.get("draft") else {})), encoding="utf-8")
    folder = sanitize_folder_name(source_title)
    output_dir = OUTPUT_DIR / folder
    if not payload.get("draft"):
        output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"reel_{clean_name}_{job['id']}_{identity}.mp4"
    output = output_dir / filename
    staged = cache / ("draft.mp4" if payload.get("draft") else filename)
    offset = start - downloaded_start
    options = {key: payload[key] for key in ("crop_x", "crop_y", "draft") if key in payload}
    if payload.get("draft") and framing == "fit":
        options["background_height"] = 320
    for attempt in range(2):
        if not is_local and not (snippet.exists() and snippet.stat().st_size > 1000):
            job.update(progress=25, step="Downloading selected footage...")
            print(f"[downloader] Fetching {end - start:.2f}s section from {url}", flush=True)
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "yt_dlp", *yt_dlp_auth_args(), "--download-sections", f"*{downloaded_start}-{end + 1}",
                "--no-playlist", "--force-keyframes-at-cuts", "-f", _format_string(_pick_height(payload.get("source_duration"))),
                "--merge-output-format", "mp4", "-o", str(snippet), "--", url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, error = await process.communicate()
            if process.returncode != 0 or not snippet.exists():
                snippet.unlink(missing_ok=True)
                if not attempt:
                    print("[downloader] Section download failed; requesting fresh media links and retrying once.", flush=True)
                    continue
                raise RuntimeError(f"Section download failed: {error.decode('utf-8', errors='replace')[-500:]}")
        job.update(progress=75, step="Encoding draft preview..." if payload.get("draft") else "Encoding vertical reel...")
        print(f"[ffmpeg] Encoding {filename} ({style}, {framing})", flush=True)
        try:
            if not is_local:
                try:
                    available = (await asyncio.to_thread(probe_video, snippet))["duration"]
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    raise IncompleteRenderError(f"Downloaded section is unreadable: {exc}") from exc
                required = offset + end - start
                if available < required - 0.1:
                    raise IncompleteRenderError(f"Downloaded section is too short (need {required:.3f}s, got {available:.3f}s)")
            await asyncio.to_thread(cut_clip, video_path=snippet, start=offset, end=offset + end - start, out_path=staged, ass_path=ass_path, framing=framing, **options)
            break
        except IncompleteRenderError as exc:
            if is_local or attempt:
                raise
            snippet.unlink(missing_ok=True)
            print(f"[ffmpeg] {exc}. Downloading fresh footage and retrying once.", flush=True)
    if not staged.exists() or staged.stat().st_size <= 1000:
        raise RuntimeError("FFmpeg render failed: no complete output file was created.")
    if payload.get("draft"):
        return "draft.mp4"
    staged.replace(output)
    if not is_local:
        snippet.unlink(missing_ok=True)
    return f"{folder}/{filename}"


async def render_batch(payload: dict, job: dict, cache: Path, checkpoint=None, *, prepared=None) -> list[str]:
    metadata, cues = prepared if prepared is not None else await prepare_source(payload["url"], cache, job)
    outcomes, outputs = [], []
    job["result"] = {**(job.get("result") or {}), "clips": outcomes}
    if checkpoint:
        checkpoint()
    for index, clip in enumerate(payload["clips"]):
        job.update(step=f"Exporting selected clip {index + 1}/{len(payload['clips'])}...", progress=10)
        try:
            output = await render_clip({**clip, "source_duration": metadata.get("duration")}, job, cache / str(index), cues)
            outputs.append(output)
            outcomes.append({"index": index, "title": clip["title"], "status": "completed", "output_file": output})
            job.update(output_files=outputs[:], output_file=outputs[0])
        except Exception as exc:
            outcomes.append({"index": index, "title": clip["title"], "status": "failed", "error": str(exc)[:1000]})
            print(f"[batch] Clip {index + 1} failed: {exc}", flush=True)
        if checkpoint:
            checkpoint()
    failed = sum(item["status"] == "failed" for item in outcomes)
    if failed:
        raise RuntimeError(f"{failed} clips failed; {len(outputs)} finished clips remain in Output Gallery. Retry exports only unfinished clips.")
    return outputs


async def make_url(payload: dict, job: dict, cache: Path, checkpoint=None) -> list[str]:
    url = payload["target"]
    metadata, cues = await prepare_source(url, cache, job)
    duration = metadata.get("duration", 0)
    hooks = extract_ranked_scenes(cues, duration,
                                  max_clips=min(10, max(4, int(duration // 240) + 1)) if duration else 6)
    if not hooks:
        raise RuntimeError("No usable speech clips were found; analyze another source or select a clip manually.")
    job["result"] = {
        "status": "success", "url": url, "video_title": metadata.get("title", "Video"),
        "video_id": metadata.get("id") or extract_youtube_id(url), "duration_fmt": format_timestamp(duration),
        "recommended_framing": payload["framing"], "recommended_style": payload["style"],
        "source_width": metadata.get("width"), "source_height": metadata.get("height"),
        "hooks": [{**hook, "duration": f"{hook['end'] - hook['start']:.1f}s",
                   "cues": _caption_cues(cues, hook["start"], hook["end"])} for hook in hooks],
    }
    job["status"] = "running"
    clips = [{**payload, "url": url, "start": hook["start"], "end": hook["end"],
              "title": hook["title"], "video_title": metadata.get("title", "Video")}
             for hook in hooks]
    return await render_batch({"url": url, "clips": clips}, job, cache, checkpoint,
                              prepared=(metadata, cues))

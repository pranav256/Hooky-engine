import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hooky.web import rendering
from hooky.core.utils import vertical_crop_filter


@pytest.fixture
def media_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(rendering, "OUTPUT_DIR", tmp_path / "output")
    commands = []
    async def download(*args, **kwargs):
        commands.append(args)
        Path(args[args.index("-o") + 1]).write_bytes(b"source" * 500)
        process = Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"", b""))
        return process
    monkeypatch.setattr(rendering.asyncio, "create_subprocess_exec", download)
    monkeypatch.setattr(rendering, "probe_video", Mock(return_value={"duration": 30}))
    encoder = Mock(side_effect=lambda **kwargs: kwargs["out_path"].write_bytes(b"encoded" * 500))
    monkeypatch.setattr(rendering, "cut_clip", encoder)
    return commands, encoder


def clip_payload():
    return {"url": "https://example.com/video", "start": 10.35, "end": 13.6,
            "style": "gold", "framing": "fit", "title": "Shared Title", "video_title": "Source"}


def test_manual_crop_position_is_applied_only_to_crop_framing():
    center = vertical_crop_filter("center")
    left = vertical_crop_filter("center", crop_x=0)
    upper = vertical_crop_filter("center", crop_y=0)
    assert center.endswith("crop=1080:1920")
    assert left.endswith("crop=1080:1920:(iw-ow)*0.000000:(ih-oh)*0.500000")
    assert upper.endswith("crop=1080:1920:(iw-ow)*0.500000:(ih-oh)*0.000000")
    assert vertical_crop_filter("fit", crop_x=0, crop_y=1).startswith("split[a][b];")
    with pytest.raises(ValueError):
        vertical_crop_filter("center", crop_x=float("nan"))


def test_batch_checkpoints_each_clip_outcome_and_keeps_partial_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(rendering, "prepare_source", AsyncMock(return_value=({"title": "Source", "duration": 30}, [])))
    render = AsyncMock(side_effect=["Source/reel_one.mp4", RuntimeError("encode failed")])
    monkeypatch.setattr(rendering, "render_clip", render)
    job = {"id": "batch_fixture"}
    checkpoints = []
    payload = {"url": "https://example.com/video", "clips": [
        {"title": "One", "start": 0, "end": 5}, {"title": "Two", "start": 5, "end": 10},
    ]}
    with pytest.raises(RuntimeError, match="1 clips failed"):
        asyncio.run(rendering.render_batch(payload, job, tmp_path / "cache", lambda: checkpoints.append(
            json.loads(json.dumps({"result": job["result"], "output_files": job.get("output_files", [])})))))
    assert checkpoints[0]["result"]["clips"] == []
    assert [item["status"] for item in checkpoints[1]["result"]["clips"]] == ["completed"]
    assert [item["status"] for item in checkpoints[2]["result"]["clips"]] == ["completed", "failed"]
    assert checkpoints[2]["output_files"] == ["Source/reel_one.mp4"]


def test_render_uses_edited_caption_text_without_mutating_shared_cues(tmp_path, monkeypatch, media_boundary):
    cues = [{"start": 10, "end": 12, "text": "Wrong name"}, {"start": 12, "end": 14, "text": "Preserved phrase"}]
    words = Mock(wraps=rendering.caption_words)
    monkeypatch.setattr(rendering, "caption_words", words)
    payload = {**clip_payload(), "caption_edits": [{"start": 10, "end": 12, "text": "Correct name"}]}
    asyncio.run(rendering.render_clip(payload, {"id": "edited"}, tmp_path / "cache", cues))
    assert words.call_args.args[0][0]["text"] == "Correct name"
    assert words.call_args.args[0][1]["text"] == "Preserved phrase"
    assert cues[0]["text"] == "Wrong name"
    assert "CORRECT" in next((tmp_path / "cache").glob("*.ass")).read_text(encoding="utf-8")


def test_stale_caption_edits_fail_before_downloading(tmp_path, media_boundary):
    payload = {**clip_payload(), "caption_edits": [{"start": 999, "end": 1000, "text": "Stale"}]}
    with pytest.raises(ValueError, match="no longer matches"):
        asyncio.run(rendering.render_clip(payload, {"id": "stale"}, tmp_path / "cache", []))
    assert media_boundary[0] == []


def test_fractional_offsets_overlap_captions_and_unique_atomic_outputs(tmp_path, monkeypatch, media_boundary):
    commands, encoder = media_boundary
    ass = Mock(return_value="ASS test")
    words = Mock(return_value=[{"word": "test", "start": 0, "end": 1}])
    monkeypatch.setattr(rendering, "caption_words", words)
    monkeypatch.setattr(rendering, "build_ass", ass)
    cues = [{"start": 9, "end": 11, "text": "leading"}, {"start": 12, "end": 15, "text": "trailing"}]
    first = asyncio.run(rendering.render_clip(clip_payload(), {"id": "render_a"}, tmp_path / "cache-a", cues))
    second = asyncio.run(rendering.render_clip(clip_payload(), {"id": "render_b"}, tmp_path / "cache-b", cues))
    assert first != second
    assert (rendering.OUTPUT_DIR / first).exists() and (rendering.OUTPUT_DIR / second).exists()
    assert commands[0][commands[0].index("--download-sections") + 1] == "*10-14.6"
    assert "--force-keyframes-at-cuts" in commands[0]
    assert encoder.call_args.kwargs["start"] == pytest.approx(0.35)
    assert encoder.call_args.kwargs["end"] == pytest.approx(3.6)
    assert encoder.call_args.kwargs["out_path"].is_relative_to(tmp_path / "cache-b")
    relative = words.call_args.args[0]
    assert relative[0]["start"] == 0 and relative[0]["end"] == pytest.approx(0.65)
    assert relative[1]["start"] == pytest.approx(1.65) and relative[1]["end"] == pytest.approx(3.25)


@pytest.mark.parametrize("failure", ["download", "encode", "empty"])
def test_render_failure_does_not_publish_output(tmp_path, monkeypatch, media_boundary, failure):
    if failure == "download":
        process = Mock(returncode=1)
        process.communicate = AsyncMock(return_value=(b"", b"download refused"))
        monkeypatch.setattr(rendering.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    elif failure == "encode":
        monkeypatch.setattr(rendering, "cut_clip", Mock(side_effect=RuntimeError("Encoder failed")))
    else:
        monkeypatch.setattr(rendering, "cut_clip", Mock())
    with pytest.raises(RuntimeError):
        asyncio.run(rendering.render_clip(clip_payload(), {"id": "render_failed"}, tmp_path / "cache", []))
    assert list(rendering.OUTPUT_DIR.rglob("*.mp4")) == []


@pytest.mark.parametrize("fails_again", [False, True])
def test_incomplete_remote_render_retries_once_with_fresh_footage(tmp_path, monkeypatch, media_boundary, fails_again):
    commands, encoder = media_boundary
    attempts = []

    def encode(**kwargs):
        attempts.append(kwargs)
        assert kwargs["video_path"].read_bytes() == b"source" * 500
        if len(attempts) == 1 or fails_again:
            kwargs["video_path"].write_bytes(b"incomplete footage")
            raise rendering.IncompleteRenderError("expected 3.250s, got 1.000s")
        encoder(**kwargs)

    monkeypatch.setattr(rendering, "cut_clip", encode)
    job = {"id": "retry"}
    if fails_again:
        with pytest.raises(rendering.IncompleteRenderError, match="expected 3.250s"):
            asyncio.run(rendering.render_clip(clip_payload(), job, tmp_path / "cache", []))
        assert list(rendering.OUTPUT_DIR.rglob("*.mp4")) == []
    else:
        output = asyncio.run(rendering.render_clip(clip_payload(), job, tmp_path / "cache", []))
        assert (rendering.OUTPUT_DIR / output).read_bytes() == b"encoded" * 500
    assert len(attempts) == len(commands) == 2


def test_failed_download_discards_partial_section_and_requests_fresh_media_links(tmp_path, monkeypatch, media_boundary):
    download = rendering.asyncio.create_subprocess_exec
    calls = []

    async def download_with_expired_link(*args, **kwargs):
        calls.append(args)
        destination = Path(args[args.index("-o") + 1])
        if len(calls) == 1:
            destination.write_bytes(b"partial footage" * 100)
            return Mock(returncode=1, communicate=AsyncMock(return_value=(b"", b"HTTP Error 403: Forbidden")))
        assert not destination.exists()
        return await download(*args, **kwargs)

    monkeypatch.setattr(rendering.asyncio, "create_subprocess_exec", download_with_expired_link)
    output = asyncio.run(rendering.render_clip(clip_payload(), {"id": "download_retry"}, tmp_path / "cache", []))
    assert (rendering.OUTPUT_DIR / output).read_bytes() == b"encoded" * 500
    assert len(calls) == 2
    media_boundary[1].assert_called_once()


@pytest.mark.parametrize("first_probe", [{"duration": 1}, ValueError("no video stream")])
def test_incomplete_download_is_replaced_before_encoding(tmp_path, monkeypatch, media_boundary, first_probe):
    probe = Mock(side_effect=[first_probe, {"duration": 5}])
    monkeypatch.setattr(rendering, "probe_video", probe)
    output = asyncio.run(rendering.render_clip(clip_payload(), {"id": "short_download"}, tmp_path / "cache", []))
    assert (rendering.OUTPUT_DIR / output).is_file()
    assert len(media_boundary[0]) == 2
    media_boundary[1].assert_called_once()


def test_persistently_short_download_never_reaches_encoder(tmp_path, monkeypatch, media_boundary):
    monkeypatch.setattr(rendering, "probe_video", Mock(return_value={"duration": 1}))
    with pytest.raises(rendering.IncompleteRenderError, match="Downloaded section is too short"):
        asyncio.run(rendering.render_clip(clip_payload(), {"id": "short_source"}, tmp_path / "cache", []))
    assert len(media_boundary[0]) == 2
    media_boundary[1].assert_not_called()
    assert not list(rendering.OUTPUT_DIR.rglob("*.mp4"))


def test_incomplete_local_render_keeps_uploaded_source_without_retry(tmp_path, monkeypatch, media_boundary):
    source = tmp_path / "uploaded.mp4"
    source.write_bytes(b"uploaded source")
    monkeypatch.setattr(rendering, "local_source", lambda url: source)
    encoder = Mock(side_effect=rendering.IncompleteRenderError("incomplete local media"))
    monkeypatch.setattr(rendering, "cut_clip", encoder)
    with pytest.raises(rendering.IncompleteRenderError):
        asyncio.run(rendering.render_clip({**clip_payload(), "url": "local:" + "a" * 32}, {"id": "local"}, tmp_path / "cache", []))
    encoder.assert_called_once()
    assert source.read_bytes() == b"uploaded source"
    assert media_boundary[0] == []


def test_make_uses_same_render_path_without_paid_analysis(tmp_path, monkeypatch):
    prepare = AsyncMock(return_value=({"title": "Source", "duration": 50}, [{"start": 0, "end": 50, "text": "Source text"}]))
    monkeypatch.setattr(rendering, "prepare_source", prepare)
    monkeypatch.setattr(rendering, "extract_ranked_scenes", Mock(return_value=[{"title": "Chosen", "start": 1.25, "end": 20.5}]))
    async def preview_before_render(payload, job, cache, cues):
        assert job["result"]["hooks"][0]["title"] == "Chosen"
        assert job["result"]["url"] == "https://example.com/video"
        assert job["result"]["hooks"][0]["duration"] == "19.2s"
        assert job["result"]["hooks"][0]["cues"] == cues
        return "Source/reel.mp4"
    render = AsyncMock(side_effect=preview_before_render)
    monkeypatch.setattr(rendering, "render_clip", render)
    job = {"id": "make_a", "status": "running"}
    outputs = asyncio.run(rendering.make_url({"target": "https://example.com/video", "style": "gold", "framing": "center"}, job, tmp_path))
    assert outputs == ["Source/reel.mp4"]
    assert render.call_args.args[0]["start"] == 1.25
    assert render.call_args.args[0]["source_duration"] == 50
    assert job["status"] == "running"
    prepare.assert_awaited_once()
    monkeypatch.setattr(rendering, "extract_ranked_scenes", Mock(return_value=[]))
    with pytest.raises(RuntimeError, match="No usable"):
        asyncio.run(rendering.make_url({"target": "https://example.com/empty"}, job, tmp_path))


def test_make_continues_after_failed_clip_and_checkpoints_each_outcome(tmp_path, monkeypatch):
    prepare = AsyncMock(return_value=({"title": "Source", "duration": 60}, []))
    monkeypatch.setattr(rendering, "prepare_source", prepare)
    hooks = [{"title": str(i), "start": i * 10, "end": i * 10 + 5} for i in range(3)]
    monkeypatch.setattr(rendering, "extract_ranked_scenes", lambda *args, **kwargs: hooks)
    render = AsyncMock(side_effect=["Source/first.mp4", rendering.IncompleteRenderError("short output"), "Source/last.mp4"])
    monkeypatch.setattr(rendering, "render_clip", render)
    job = {"id": "make_partial", "status": "running", "result": None}
    checkpoints = []
    with pytest.raises(RuntimeError, match="1 clips failed; 2 finished clips"):
        asyncio.run(rendering.make_url({"target": "https://example.com/video", "style": "gold", "framing": "fit"}, job, tmp_path,
                                      checkpoint=lambda: checkpoints.append(json.loads(json.dumps(job)))))
    prepare.assert_awaited_once()
    assert render.await_count == 3
    assert [clip["status"] for clip in job["result"]["clips"]] == ["completed", "failed", "completed"]
    assert job["output_files"] == ["Source/first.mp4", "Source/last.mp4"]
    assert len(checkpoints[0]["result"]["hooks"]) == 3
    assert [len(snapshot["result"]["clips"]) for snapshot in checkpoints] == [0, 1, 2, 3]


def test_manual_caption_track_is_downloaded_without_playlist_traversal(tmp_path, monkeypatch):
    from hooky.web import analyzer
    monkeypatch.setattr(analyzer, "yt_dlp_auth_args", lambda: [])
    commands = []
    async def manual_captions(*args, **kwargs):
        commands.append(args)
        prefix = Path(args[args.index("-o") + 1])
        prefix.with_name(prefix.name + ".en.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nManual dialogue\n", encoding="utf-8")
        process = Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"", b""))
        return process
    monkeypatch.setattr(analyzer.asyncio, "create_subprocess_exec", manual_captions)
    path = asyncio.run(analyzer.download_captions("https://example.com/video?list=playlist", tmp_path / "manual"))
    assert "Manual dialogue" in path.read_text(encoding="utf-8")
    assert "--write-subs" in commands[0] and "--write-auto-sub" in commands[0] and "--no-playlist" in commands[0]

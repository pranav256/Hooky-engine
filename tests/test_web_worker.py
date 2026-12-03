import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hooky import config
from hooky.web import worker


def test_short_source_ranked_scenes_stay_inside_media_and_refresh_duration():
    from hooky.web.analyzer import extract_ranked_scenes

    cues = [{"start": 0, "end": 12, "text": "This startup lesson explains why talking to customers first saves your team time and money."}]
    hooks = extract_ranked_scenes(cues, 12)
    assert len(hooks) == 1
    assert (hooks[0]["start"], hooks[0]["end"]) == (0, 12)
    assert hooks[0]["duration_seconds"] == 12


def test_ai_suggestions_are_bounded_and_overlaps_removed():
    from hooky.web.analyzer import _bound_hooks

    hooks = _bound_hooks([
        {"start": 0, "end": 110}, {"start": 80, "end": 100},
        {"start": 95, "end": 130}, {"start": 150, "end": 170},
        {"start": float("nan"), "end": 10},
    ], 120)
    assert [(hook["start"], hook["end"]) for hook in hooks] == [(0, 90), (95, 120)]


def test_worker_only_publishes_changed_progress_and_final_state(tmp_path, monkeypatch, capsys):
    from hooky.web import analyzer
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())

    async def delayed_analysis(url, job):
        await asyncio.sleep(0.45)
        job["progress"] = 40
        await asyncio.sleep(0.45)
        job["status"] = "completed"
        return {"hooks": []}

    monkeypatch.setattr(analyzer, "run_analysis_pipeline", delayed_analysis)
    job = {"id": "progress_fixture", "type": "analyze", "status": "running", "progress": 5}
    assert asyncio.run(worker.run({"job": job, "payload": {"url": "https://example.com/video"}})) == 0
    events = [json.loads(line.removeprefix(worker.EVENT_PREFIX))
              for line in capsys.readouterr().out.splitlines() if line.startswith(worker.EVENT_PREFIX)]
    assert [event["progress"] for event in events] == [5, 40, 100]
    assert events[-1]["status"] == "completed"
    assert events[-1]["result"] == {"hooks": []}


def test_batch_worker_emits_immediate_clip_checkpoint(tmp_path, monkeypatch, capsys):
    from hooky.web import rendering
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())

    async def batch(payload, job, cache, checkpoint):
        job["result"] = {"clips": [{"index": 0, "title": "Done", "status": "completed", "output_file": "Source/reel.mp4"}]}
        job.update(output_file="Source/reel.mp4", output_files=["Source/reel.mp4"])
        checkpoint()
        raise RuntimeError("second clip was interrupted")

    monkeypatch.setattr(rendering, "render_batch", batch)
    job = {"id": "batch_checkpoint", "type": "batch", "status": "running", "progress": 5}
    assert asyncio.run(worker.run({"job": job, "payload": {"url": "https://example.com/video"}})) == 1
    events = [json.loads(line.removeprefix(worker.EVENT_PREFIX))
              for line in capsys.readouterr().out.splitlines() if line.startswith(worker.EVENT_PREFIX)]
    assert events[0]["result"]["clips"][0]["status"] == "completed"
    assert events[0]["output_files"] == ["Source/reel.mp4"]
    assert events[-1]["status"] == "failed"


@pytest.mark.parametrize("target", ["https://example.com/video", "local:" + "a" * 32])
def test_make_worker_publishes_outputs_after_clip_failure(tmp_path, monkeypatch, capsys, target):
    from hooky.web import rendering

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())
    monkeypatch.setattr(rendering, "prepare_source", AsyncMock(return_value=({"title": "Source", "duration": 60}, [])))
    monkeypatch.setattr(rendering, "extract_ranked_scenes", lambda *args, **kwargs: [
        {"title": "Failed", "start": 0, "end": 5}, {"title": "Saved", "start": 10, "end": 15}])
    monkeypatch.setattr(rendering, "render_clip", AsyncMock(side_effect=[RuntimeError("bad segment"), "Source/saved.mp4"]))
    job = {"id": "make_checkpoint", "type": "make", "status": "running", "progress": 5}
    assert asyncio.run(worker.run({"job": job, "payload": {"target": target, "style": "gold", "framing": "fit"}})) == 1
    events = [json.loads(line.removeprefix(worker.EVENT_PREFIX))
              for line in capsys.readouterr().out.splitlines() if line.startswith(worker.EVENT_PREFIX)]
    assert len(events[0]["result"]["hooks"]) == 2
    assert events[-2]["status"] == "running"
    assert [clip["status"] for clip in events[-2]["result"]["clips"]] == ["failed", "completed"]
    assert events[-2]["output_files"] == ["Source/saved.mp4"]
    assert events[-1]["status"] == "failed" and events[-1]["output_files"] == ["Source/saved.mp4"]


@pytest.mark.parametrize("outcome", ["success", "ai_fallback", "source_failure", "metadata_failure"])
def test_analysis_worker_publishes_job_progress_and_result(tmp_path, monkeypatch, capsys, outcome):
    from hooky.web import analyzer

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())
    metadata = {"title": "Sample source", "duration": 60, "id": "EDCwQe7P8T0"}
    if outcome == "metadata_failure":
        metadata["title"] = None
    cues = [{"start": i * 2, "end": i * 2 + 2, "text": "A useful idea about code and investing."}
            for i in range(30)]
    prepare = AsyncMock(return_value=(metadata, cues))
    if outcome == "source_failure":
        prepare.side_effect = RuntimeError("Source unavailable")
    monkeypatch.setattr(analyzer, "prepare_source", prepare)
    generate = Mock(return_value=json.dumps([{"start": 0, "end": 20, "title": "Chosen hook"}]))
    if outcome == "ai_fallback":
        generate.side_effect = RuntimeError("AI unavailable")
    monkeypatch.setattr(analyzer, "generate", generate)
    density = Mock(wraps=analyzer.calculate_hook_density)
    monkeypatch.setattr(analyzer, "calculate_hook_density", density)
    job = {"id": "analysis_fixture", "type": "analyze", "status": "running", "progress": 5}

    code = asyncio.run(worker.run({"job": job, "payload": {"url": "https://example.com/video"}}))

    assert prepare.call_args.args[2] is job
    events = [json.loads(line.removeprefix(worker.EVENT_PREFIX))
              for line in capsys.readouterr().out.splitlines() if line.startswith(worker.EVENT_PREFIX)]
    assert events[-1]["result"] == job["result"]
    assert job["logs"]
    if outcome == "source_failure":
        assert code == 1 and events[-1]["status"] == "failed"
        assert job["error"] == "Source unavailable"
        assert job["result"]["hooks"] == []
        generate.assert_not_called()
        density.assert_not_called()
    elif outcome == "metadata_failure":
        assert code == 1 and events[-1]["status"] == "failed"
        assert job["result"]["status"] == "partial"
        assert job["result"]["error"] == job["error"]
        generate.assert_not_called()
        density.assert_called_once_with(cues)
    else:
        assert code == 0 and events[-1]["status"] == "completed"
        assert events[-1]["progress"] == 100
        assert job["result"]["video_title"] == metadata["title"]
        assert job["result"]["hooks"]
        assert job["step_number"] == 5
        generate.assert_called_once()
        density.assert_called_once_with(cues)
    if outcome in {"ai_fallback", "metadata_failure"}:
        hook = job["result"]["hooks"][0]
        assert (hook["start"], hook["end"]) == (0, 24)
        assert hook["selection_method"] == "Speech and keyword suggestion"
        assert hook["hook_quote"] == "A useful idea about code and investing"
        assert [line["text"] for line in hook["dialogue"]] == [cue["text"] for cue in cues[:12]]
        if outcome == "ai_fallback":
            assert hook["cues"] == cues[:12]


@pytest.mark.parametrize("target", ["", "@example", "local"])
def test_cli_worker_keeps_queue_done_markers_and_owns_its_outputs(tmp_path, monkeypatch, target):
    output = tmp_path / "output"
    links, channels = tmp_path / "links.txt", tmp_path / "channels.txt"
    links.write_text("https://example.com/video\n")
    channels.write_text("@example\n")
    for name, value in (("OUTPUT_DIR", output), ("PROJECT_ROOT", tmp_path), ("LINKS_FILE", links), ("CHANNELS_FILE", channels)):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())
    original = links.read_text()
    async def fake_cli(*args, **kwargs):
        job_links = Path(args[args.index("--links") + 1])
        job_channels = Path(kwargs["env"]["CHANNELS_FILE"])
        if not target:
            assert job_links == links and job_channels == channels
            job_links.write_text("# DONE https://example.com/video\n")
        else:
            assert job_links.is_relative_to(output / "web_cache" / "make_fixture")
            assert job_channels.is_relative_to(output / "web_cache" / "make_fixture")
        owned = Path(kwargs["env"]["OUTPUT_DIR"])
        assert owned == output / "make_fixture"
        reel = owned / "Source" / "reel_finished.mp4"
        reel.parent.mkdir(parents=True)
        reel.write_bytes(b"valid clip" * 300)
        return Mock(wait=AsyncMock(return_value=0))
    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", fake_cli)
    job = {"id": "make_fixture", "type": "make", "status": "running", "progress": 5}
    assert asyncio.run(worker.run({"job": job, "payload": {"target": target, "style": "gold", "framing": "center"}})) == 0
    assert job["output_file"] == "make_fixture/Source/reel_finished.mp4"
    assert (output / job["output_file"]).exists()
    assert links.read_text() == ("# DONE https://example.com/video\n" if not target else original)


def test_empty_cli_job_cannot_claim_another_workers_output(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    for name, value in (("OUTPUT_DIR", output), ("PROJECT_ROOT", tmp_path), ("LINKS_FILE", tmp_path / "links.txt"), ("CHANNELS_FILE", tmp_path / "channels.txt")):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())
    async def concurrent_render(*args, **kwargs):
        (output / "reel_other_worker.mp4").write_bytes(b"other worker" * 300)
        return Mock(wait=AsyncMock(return_value=0))
    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", concurrent_render)
    job = {"id": "make_empty", "type": "make", "status": "running", "progress": 5}
    assert asyncio.run(worker.run({"job": job, "payload": {"target": "", "style": "gold", "framing": "center"}})) == 1
    assert job["status"] == "failed" and not job.get("output_file")
    assert "no new complete reels" in job["error"]


@pytest.mark.parametrize("kind", ["render_clip", "draft"])
@pytest.mark.parametrize("url", ["local:" + "a" * 32, "https://example.com/video"], ids=["local", "remote"])
def test_render_worker_delegates_source_preparation_to_shared_renderer(tmp_path, monkeypatch, kind, url):
    from hooky.web import analyzer, rendering

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(worker.os, "environ", os.environ.copy())
    prepare = AsyncMock(side_effect=AssertionError("Only the shared renderer prepares sources"))
    monkeypatch.setattr(analyzer, "prepare_source", prepare)
    monkeypatch.setattr(rendering, "prepare_source", prepare)
    render = AsyncMock(return_value="Source/reel.mp4")
    monkeypatch.setattr(rendering, "render_clip", render)
    job = {"id": "render_fixture", "type": kind, "status": "running", "progress": 5}
    payload = {"url": url, "start": 1, "end": 10, "style": "gold", "framing": "center", "draft": kind == "draft"}

    assert asyncio.run(worker.run({"job": job, "payload": payload})) == 0
    render.assert_awaited_once_with(payload, job, tmp_path / "web_cache" / job["id"])
    prepare.assert_not_awaited()
    assert job["status"] == "completed" and job["progress"] == 100
    if kind == "draft":
        assert job["result"] == {"draft_url": "/api/jobs/render_fixture/draft"}
        assert "output_file" not in job
    else:
        assert job["output_file"] == "Source/reel.mp4"
        assert job["output_files"] == ["Source/reel.mp4"]

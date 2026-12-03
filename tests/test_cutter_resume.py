"""Renderer resume behavior without running FFmpeg."""
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from hooky.core import cutter


def test_incomplete_render_reports_duration_and_preserves_existing_output(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    output = tmp_path / "reel.mp4"
    source.write_bytes(b"source")
    output.write_bytes(b"previous complete reel")

    def encode(command, **kwargs):
        Path(command[-1]).write_bytes(b"short output")
        return CompletedProcess(command, 0, stderr="")

    monkeypatch.setattr(cutter.subprocess, "run", encode)
    monkeypatch.setattr(cutter, "has_audio", lambda path: True)
    monkeypatch.setattr(cutter, "get_stream_durations", lambda path: {"video": 2.0, "audio": 5.0})
    with pytest.raises(cutter.IncompleteRenderError, match=r"expected 5\.000s, got video 2\.000s, audio 5\.000s"):
        cutter.cut_clip(source, 1, 6, output)
    assert output.read_bytes() == b"previous complete reel"
    assert not list(tmp_path.glob("*.tmp.mp4"))


def test_completed_clip_is_reused_when_source_and_window_match(tmp_path: Path,
                                                               monkeypatch) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    calls: list[Path] = []

    def fake_cut(video, start, end, output, ass_path=None, framing="center"):
        calls.append(output)
        output.write_bytes(b"rendered")
        return output

    monkeypatch.setattr(cutter, "cut_clip", fake_cut)
    monkeypatch.setattr(cutter, "has_audio", lambda path: False)
    monkeypatch.setattr(cutter, "_valid_render", lambda path, duration, **kwargs: True)
    clips = [{"start": 1.0, "end": 5.0, "reason": "test"}]
    out = tmp_path / "out"

    cutter.cut_all_clips(source, clips, output_dir=out, make_covers=False)
    cutter.cut_all_clips(source, clips, output_dir=out, make_covers=False)

    assert len(calls) == 1
    assert calls[0].exists()
    assert calls[0].parent == out


def test_renderer_limits_subtitle_work_and_uses_small_fit_background(
        tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    captured = {}

    def fake_ass(words, start, end, style):
        captured["words"] = words
        return "[Events]\n"

    def fake_cut(video, start, end, output, **kwargs):
        captured["kwargs"] = kwargs
        output.write_bytes(b"rendered")
        return output

    monkeypatch.setattr(cutter, "build_ass", fake_ass)
    monkeypatch.setattr(cutter, "cut_clip", fake_cut)
    monkeypatch.setattr(cutter, "has_audio", lambda path: False)
    monkeypatch.setattr(cutter, "_valid_render", lambda path, duration, **kwargs: True)
    words = [
        {"start": 1.5, "end": 2.0, "word": "inside"},
        {"start": 12.0, "end": 13.0, "word": "outside"},
    ]

    cutter.cut_all_clips(
        source,
        [{"start": 1.0, "end": 5.0, "framing": "fit"}],
        output_dir=tmp_path / "out",
        make_covers=False,
        words=words,
    )

    assert [word["word"] for word in captured["words"]] == ["inside"]
    assert captured["kwargs"]["background_height"] == 480


@pytest.mark.parametrize("streams,require_audio,valid", [
    ({"video": 3.0, "audio": 3.02}, True, True),
    ({"video": 1.0, "audio": 3.02}, True, False),
    ({"video": 3.0, "audio": 1.0}, True, False),
    ({"video": 3.0}, True, False),
    ({"video": 3.0}, False, True),
    ({"audio": 3.0}, False, False),
])
def test_render_validates_every_required_stream(tmp_path, monkeypatch, streams, require_audio, valid):
    output = tmp_path / "reel.mp4"
    output.write_bytes(b"reel")
    monkeypatch.setattr(cutter, "get_stream_durations", lambda path: streams)
    assert cutter._valid_render(output, 3, require_audio=require_audio) is valid


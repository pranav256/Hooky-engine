"""Offline coverage for shared media utilities."""
import pytest

from hooky.core import utils
from hooky.core.utils import validate_video_url


@pytest.mark.parametrize("url", [
    "https://:443/video.mp4",
    "http://:80",
    "https://@/video.mp4",
    "https://user@/video.mp4",
    "https://user:password@:443/video.mp4",
])
def test_video_url_rejects_authority_without_hostname(url):
    assert validate_video_url(url) is False


@pytest.mark.parametrize("url", [
    "https://example.com/video.mp4",
    "http://localhost:8000/video.mp4",
    "https://127.0.0.1:443/video.mp4",
    "http://[::1]:8000/video.mp4",
    "https://user:password@example.com/video.mp4",
    "  https://example.com/video.mp4  ",
])
def test_video_url_accepts_http_sources_with_hostname(url):
    assert validate_video_url(url) is True


def test_stream_durations_use_primary_tracks_and_cache_packet_fallback(tmp_path, monkeypatch):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"media")
    monkeypatch.setattr(utils, "_probe_media_cached", lambda *args: {"streams": [
        {"codec_type": "video", "duration": "N/A"},
        {"codec_type": "audio", "duration": "4.0"},
        {"codec_type": "audio", "duration": "1.0"},
    ]})
    calls = []

    def probe(command, **kwargs):
        calls.append(command)
        kwargs["stdout"].write("pts_time=2.000|duration_time=0.500\npts_time=4.500|duration_time=0.500\n")

    monkeypatch.setattr(utils.subprocess, "run", probe)
    assert utils.get_stream_durations(source) == {"video": 3.0, "audio": 4.0}
    assert utils.get_stream_durations(source) == {"video": 3.0, "audio": 4.0}
    assert len(calls) == 1
    assert calls[0][calls[0].index("-select_streams") + 1] == "v:0"


@pytest.mark.parametrize("duration", ["nan", "inf", "0", "-1"])
def test_stream_durations_reject_unverifiable_timing(tmp_path, monkeypatch, duration):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"media")
    monkeypatch.setattr(utils, "_probe_media_cached", lambda *args: {"streams": [{"codec_type": "video", "duration": duration}]})
    with pytest.raises(ValueError, match="verify video stream"):
        utils.get_stream_durations(source)

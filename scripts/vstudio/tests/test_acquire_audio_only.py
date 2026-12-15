"""Audio-only acquisition for summary jobs, and its fallback to the full video."""

import subprocess

import pytest

from vstudio import acquire as acq
from vstudio import media


@pytest.mark.parametrize("audio_only, audio, video, duration, height, message", [
    (True, False, False, 10, None, "audio"),
    (True, True, False, None, None, "duration"),
    (False, True, False, 10, None, "picture"),
    (True, True, True, 10, 360, "selected format"),
    (False, True, True, 10, 1080, "selected format"),
])
def test_mismatched_download_is_not_accepted(tmp_path, monkeypatch, audio_only,
                                             audio, video, duration, height, message):
    monkeypatch.setattr(acq, "download_url", lambda *a, **k: (
        tmp_path / "track", {"vcodec": "none" if audio_only else "h264"}))
    monkeypatch.setattr(acq, "probe_media", lambda path: {
        "has_audio": audio, "has_video": video, "duration": duration, "height": height})
    with pytest.raises(RuntimeError, match=message):
        acq.acquire("https://youtu.be/abc", tmp_path, audio_only=audio_only)


@pytest.mark.parametrize("output", ["", "not JSON", "{}", '{"filepath": "missing"}'])
def test_missing_or_invalid_download_record_is_rejected(tmp_path, monkeypatch, output):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, output, "")
    monkeypatch.setattr(media.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="yt-dlp did not"):
        acq.acquire("https://b23.tv/abc", tmp_path, audio_only=True)


def test_partial_file_is_not_used_as_the_result(tmp_path, monkeypatch):
    def run(command, **kwargs):
        (tmp_path / "media" / "media.m4a.part").write_bytes(b"partial")
        return subprocess.CompletedProcess(command, 1, "", "connection lost")
    monkeypatch.setattr(media.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="connection lost"):
        acq.acquire("https://b23.tv/abc", tmp_path, audio_only=True)


def test_cover_art_is_not_a_video_stream(tmp_path, monkeypatch):
    def run(command, **kwargs):
        assert "stream_disposition=attached_pic" in " ".join(command)
        return subprocess.CompletedProcess(command, 0, """
            {"streams":[{"codec_type":"video","disposition":{"attached_pic":1}},
                        {"codec_type":"audio"}],"format":{"duration":"99"}}
        """)
    monkeypatch.setattr(media.subprocess, "run", run)
    facts = media.probe_media(tmp_path / "cover.m4a")
    assert facts["has_audio"] and not facts["has_video"]


def test_a_frame_cannot_be_taken_from_an_audio_only_job(tmp_path):
    import json

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"media": str(tmp_path / "audio.m4a"), "audio_only": True}))
    with pytest.raises(RuntimeError, match="audio only"):
        media.take_frame(manifest, "00:01:00")

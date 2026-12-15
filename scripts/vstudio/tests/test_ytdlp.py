"""The default URL path uses yt-dlp once for both media and metadata."""

import json
import subprocess
from pathlib import Path

import pytest

from vstudio import acquire as acq, media
from vstudio.timestamps import deep_link


def _download(monkeypatch, *, video=False, **fields):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if "--cookies" in command:
            jar = Path(command[command.index("--cookies") + 1])
            assert jar.read_text() == "original"
            jar.write_text("changed")
        assert command[1:3] == ["-m", "yt_dlp"]
        path = Path(command[command.index("-P") + 1]) / ("media.mkv" if video else "media.m4a")
        path.write_bytes(b"track")
        youtube = "youtu" in command[-1]
        info = dict(title="Clip", description="An example", uploader="Author",
                    upload_date="20260901", id="abc" if youtube else "BVabc_p2",
                    extractor_key="Youtube" if youtube else "BiliBili",
                    filepath=str(path), format_id="22" if video else "251",
                    vcodec="h264" if video else "none")
        info.update(fields)
        return subprocess.CompletedProcess(command, 0, json.dumps(info), "")

    monkeypatch.setattr(media.subprocess, "run", run)
    monkeypatch.setattr(acq, "probe_media", lambda p: {
        "has_audio": True, "has_video": video, "width": 640 if video else None,
        "height": 360 if video else None, "duration": 64.0})
    monkeypatch.setattr(acq, "audio_streams", lambda p: [{"track": 0}])
    return calls


@pytest.mark.parametrize("url", ["https://bili2233.cn/xyz", "https://b23.tv/xyz",
                                  "https://www.bilibili.com/video/BVabc/?p=2",
                                  "https://youtu.be/abc", "https://www.youtube.com/watch?v=abc"])
def test_one_download_keeps_metadata_source_and_audio_priority(tmp_path, monkeypatch, url):
    calls = _download(monkeypatch)
    facts = acq.acquire(url, tmp_path, audio_only=True)
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[-2:] == ["--", url]
    assert "--ignore-config" in cmd and "--no-playlist" in cmd and "--cookies" not in cmd
    assert cmd[cmd.index("--js-runtimes") + 1] == "node"
    assert cmd[cmd.index("-f") + 1].startswith("bestaudio[audio_channels<=2]/bestaudio/")
    assert facts["audio_only"] and not facts["has_video"]
    assert facts["source"] == url and facts["title"] == "Clip"
    assert facts["page"] == {"description": "An example", "published": "20260901",
                              "uploader": "Author"}
    if "youtu" in url:
        assert facts["video_id"] == "abc"
        expected = "https://www.youtube.com/watch?v=abc&t=65s"
    else:
        assert facts["video_id"] == "BVabc_p2"
        expected = "https://www.bilibili.com/video/BVabc/?p=2&t=65"
    assert deep_link(facts["url"], facts["site"], 65) == expected


@pytest.mark.parametrize("audio_only", [False, True])
def test_video_and_muxed_fallback_respect_height(tmp_path, monkeypatch, audio_only):
    calls = _download(monkeypatch, video=True)
    cookies = tmp_path / "explicit.txt"
    cookies.write_text("original")
    facts = acq.acquire("https://youtu.be/abc", tmp_path, max_height=480,
                        audio_only=audio_only, cookies=cookies)
    assert len(calls) == 1
    cmd = calls[0]
    assert cookies.read_text() == "original"
    assert not Path(cmd[cmd.index("--cookies") + 1]).exists()
    selector = cmd[cmd.index("-f") + 1]
    assert selector.startswith("bestaudio") == audio_only
    assert "bestvideo[height<=?480]+bestaudio/best[height<=?480]" in selector
    assert not facts["audio_only"] and facts["has_video"]
    assert facts["stream"]["height"] == 360


def test_audio_source_without_a_video_format(tmp_path, monkeypatch):
    source = "https://example.org/episode.mp3"
    calls = _download(monkeypatch, extractor_key="Generic", webpage_url=source)
    facts = acq.acquire(source, tmp_path)
    cmd = calls[0]
    assert cmd[cmd.index("-f") + 1].endswith("/bestaudio")
    assert facts["audio_only"] and facts["url"] == source


def test_doctor_reports_a_missing_ejs(monkeypatch, capsys):
    from importlib.metadata import PackageNotFoundError
    from vstudio import cli

    def missing(name):
        if name == "yt-dlp-ejs":
            raise PackageNotFoundError(name)
        return "2026.12.12"

    monkeypatch.setattr(cli, "version", missing)
    monkeypatch.setattr(cli.asr, "backend_names", lambda: [])
    monkeypatch.setattr(cli.jobs, "load_config", lambda: {})
    assert cli.main(["doctor"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["yt_dlp_ejs"] is None


def test_job_rename_keeps_a_path_through_a_symlink(tmp_path, monkeypatch):
    from vstudio import jobs
    _download(monkeypatch)
    root = tmp_path / "alias"
    root.symlink_to(tmp_path, target_is_directory=True)
    job = jobs.new_job_dir("video", root=root)
    facts = acq.acquire("https://youtu.be/abc", job, audio_only=True)
    jobs.write_manifest(job, facts)
    renamed = jobs.rename_job(job, "new title")
    assert Path(jobs.read_manifest(renamed)["media"]).is_file()


def test_download_error_is_visible_and_does_not_restart_the_download(tmp_path, monkeypatch):
    calls = []

    def fail(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "ERROR: HTTP Error 567")

    monkeypatch.setattr(media.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="HTTP Error 567"):
        acq.acquire("https://bili2233.cn/xyz", tmp_path, audio_only=True)
    assert len(calls) == 1

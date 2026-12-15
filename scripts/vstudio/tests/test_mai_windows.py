"""The MAI path end to end: real ffmpeg windows, a fake endpoint."""

import json
import subprocess
import threading
from io import BytesIO
from pathlib import Path

import pytest

from vstudio import asr, cli
from vstudio.asr import mai
from vstudio.asr.base import Window, Word


@pytest.fixture
def clip(tmp_path):
    """75 seconds of AAC on two tracks, the shape a downloaded video has."""
    path = tmp_path / "two.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=75",
                    "-f", "lavfi", "-i", "sine=frequency=550:duration=75", "-map", "0:a",
                    "-map", "1:a", "-c:a", "aac", str(path)], check=True)
    return path


@pytest.fixture
def sent(monkeypatch):
    """Each request says one word half a second after the start of the core;
    a window listed in silent hears nothing."""
    calls, lock, silent = [], threading.Lock(), set()
    monkeypatch.setattr(mai.MaiBackend, "preflight", lambda self: None)

    def transcribe(self, window, *, context, language):
        with lock:
            calls.append((window.index, window.path.suffix, window.path.stat().st_size))
        if window.index in silent:
            return "", [], {"attempts": 1, "locale": "", "language": "English"}
        local = 0.5 + (1.0 if window.offset else 0.0)
        return f"w{window.index}", [Word(f"w{window.index}", local, local + 0.2)], \
            {"attempts": 1, "locale": "zh-CN", "language": "Chinese"}

    monkeypatch.setattr(mai.MaiBackend, "transcribe", transcribe)
    return calls, silent


def test_a_long_track_goes_up_as_overlapping_opus_windows(clip, sent, tmp_path):
    calls, _ = sent
    payload = asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t",
                             split_seconds=30, track=1)
    assert sorted(i for i, _, _ in calls) == [0, 1, 2]
    assert {suffix for _, suffix, _ in calls} == {".ogg"}
    assert payload["uploaded_format"] == "ogg" and payload["uploaded_bytes"] == sum(s for *_, s in calls)
    assert [w["start"] for w in payload["windows"]] == [0.0, 29.0, 59.0]
    assert payload["duration"] == pytest.approx(75.0, abs=0.05)
    assert [(w["text"], w["start"]) for w in payload["words"]] == [("w0", 0.5), ("w1", 30.5), ("w2", 60.5)]
    assert payload["language"] == "Chinese" and payload["window_seconds"] == 30
    transcript = (tmp_path / "asr" / "transcript.md").read_text()
    assert "[00:30–01:00] w1" in transcript
    assert not list((tmp_path / "asr" / "work").glob("windows-*/*")), "window files are deleted"


def test_a_silent_opening_does_not_decide_the_language_or_stay_cached(clip, sent, tmp_path):
    calls, silent = sent
    silent.add(0)
    payload = asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t", split_seconds=30)
    assert payload["language"] == "Chinese" and payload["windows"][0]["words"] == 0
    again = asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t", split_seconds=30)
    assert again["cache_hits"] == 2 and [i for i, *_ in calls].count(0) == 2
    assert [w["attempts"] for w in again["windows"]] == [1, 0, 0]


def test_other_hotwords_or_language_are_not_answered_from_the_cache(clip, sent, tmp_path):
    calls, _ = sent
    options = dict(provider="mai", title="t", split_seconds=30)
    asr.transcribe(clip, tmp_path / "asr", **options)
    assert asr.transcribe(clip, tmp_path / "asr", **options, context="Pico")["cache_hits"] == 0
    assert asr.transcribe(clip, tmp_path / "asr", **options, language="zh-CN")["cache_hits"] == 0
    assert len(calls) == 9


def test_a_track_shorter_than_the_container_leaves_the_last_window_empty(clip, sent, monkeypatch, tmp_path):
    calls, _ = sent
    monkeypatch.setattr(asr, "track_duration", lambda media, track: 100.0)
    payload = asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t", split_seconds=30)
    assert len(payload["windows"]) == 4 and sorted(i for i, *_ in calls) == [0, 1, 2]
    assert payload["windows"][3]["words"] == 0


def test_media_shorter_than_one_window_is_one_request(clip, sent, tmp_path):
    payload = asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t")
    assert len(sent[0]) == 1 and payload["window_seconds"] == 600 and len(payload["windows"]) == 1


def test_requests_over_the_limit_are_refused_before_anything_is_sent(clip, sent, monkeypatch, tmp_path):
    from vstudio.asr import windows

    monkeypatch.setattr(asr, "track_duration", lambda media, track: 7300.0)
    for options in ({"whole_file": True}, {"split_seconds": 7200}):
        with pytest.raises(RuntimeError, match="7200s"):
            asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t", **options)
    with pytest.raises(RuntimeError, match="at least 30"):
        asr.transcribe(clip, tmp_path / "asr", provider="mai", title="t", split_seconds=10)
    assert not sent[0]


def test_the_command_resumes_refreshes_and_cleans_up(clip, sent, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cli.main(["new", str(clip), "--job-root", str(tmp_path / "jobs")]) == 0
    job = Path(json.loads(capsys.readouterr().out)["job"])
    command = ["asr", str(job), "--provider", "mai", "--split-seconds", "30"]
    calls, _ = sent

    def run(*extra):
        assert cli.main([*command, *extra]) == 0
        return json.loads(capsys.readouterr().out)

    first = run()
    assert first["windows"] == 3 and first["cache_hits"] == 0 and first["uploaded_bytes"] > 0
    again = run()
    assert again["cache_hits"] == 3 and again["uploaded_bytes"] == 0 and len(calls) == 3
    assert run("--refresh")["cache_hits"] == 0 and len(calls) == 6
    assert run("--audio-track", "1")["cache_hits"] == 0, "another track is another recording"
    timing = json.loads((job / "timing.json").read_text())
    assert timing[-1]["cache_hits"] == 0 and timing[-1]["uploaded_bytes"] > 0
    assert cli.main(["cleanup", str(job)]) == 0
    assert not (job / "asr" / "work").exists() and clip.exists()


def test_a_local_provider_rejects_the_window_only_options(clip, tmp_path):
    with pytest.raises(RuntimeError, match="--whole-file and --refresh"):
        asr.transcribe(clip, tmp_path / "asr", provider="qwen-local", title="t", refresh=True)


def test_the_request_count_includes_retried_attempts(monkeypatch, tmp_path):
    import time
    import urllib.error

    audio = tmp_path / "w.ogg"
    audio.write_bytes(b"fake")
    monkeypatch.setattr(mai, "mai_api_key", lambda: "test")
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    tries = []

    def urlopen(request, timeout):
        tries.append(1)
        if len(tries) == 1:
            raise urllib.error.HTTPError("u", 429, "slow down", {}, None)
        return BytesIO(b'{"phrases": []}')

    monkeypatch.setattr(mai.urllib.request, "urlopen", urlopen)
    _, words, extra = mai.MaiBackend().transcribe(Window(0, audio, 0, 1), context="", language=None)
    assert extra["attempts"] == 2 and words == []


def test_the_mai_model_comes_from_the_setting_and_separates_the_cache(monkeypatch, tmp_path):
    monkeypatch.delenv(mai.MODEL_ENV, raising=False)
    assert mai.model_name() == "MAI-Transcribe-2.5"
    assert mai._definition(phrases=[], locale=None)["enhancedMode"]["model"] == "MAI-Transcribe-2.5"
    default = mai.MaiBackend().cache_tag
    monkeypatch.setenv(mai.MODEL_ENV, "MAI-Transcribe-2")
    assert mai._definition(phrases=[], locale=None)["enhancedMode"]["model"] == "MAI-Transcribe-2"
    assert mai.MaiBackend().cache_tag != default
    assert mai.MaiBackend().report()["model"] == "MAI-Transcribe-2"
    monkeypatch.setenv(mai.MODEL_ENV, "whisper-1")
    with pytest.raises(RuntimeError, match="MAI-Transcribe"):
        mai.model_name()


def test_configure_and_asr_choose_the_mai_model(clip, sent, monkeypatch, tmp_path, capsys):
    from vstudio import jobs
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    # Set first so monkeypatch restores the absence: configure and asr both write it.
    monkeypatch.setenv(mai.MODEL_ENV, "unset")
    monkeypatch.delenv(mai.MODEL_ENV)
    assert cli.main(["configure", "--mai-model", "MAI-Transcribe-2.5"]) == 0
    capsys.readouterr()
    assert jobs.load_config()[mai.MODEL_ENV] == "MAI-Transcribe-2.5"
    assert cli.main(["new", str(clip), "--job-root", str(tmp_path / "jobs")]) == 0
    job = json.loads(capsys.readouterr().out)["job"]
    assert cli.main(["asr", job, "--provider", "mai"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "MAI-Transcribe-2.5"
    assert cli.main(["asr", job, "--provider", "mai", "--mai-model", "MAI-Transcribe-2"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "MAI-Transcribe-2"
    assert jobs.read_manifest(Path(job))["asr_model"] == "MAI-Transcribe-2"


def test_the_cli_names_the_same_model_setting_as_the_backend():
    assert cli.MAI_MODEL_ENV == mai.MODEL_ENV

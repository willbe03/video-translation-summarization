"""Planning overlapping windows and cutting each one straight from the source."""

import array
import subprocess

import pytest

from vstudio.asr.base import Capabilities
from vstudio.asr.windows import Span, choose_format, encode_span, plan_spans, track_duration


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, args)],
                          check=True, capture_output=True).stdout


def pcm(path, *extra):
    return array.array("h", ffmpeg("-i", path, *extra, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"))


def test_short_media_is_one_window():
    assert plan_spans(660, seconds=600, overlap=1) == [Span(0, 0.0, 660)]
    assert len(plan_spans(9, seconds=3, overlap=1)) == 3
    assert plan_spans(5000, seconds=None, overlap=1) == [Span(0, 0.0, 5000)]


def test_internal_seams_are_padded_and_a_short_tail_joins_the_last_window():
    spans = plan_spans(6801.2, seconds=600, overlap=1)
    assert len(spans) == 12
    assert spans[0] == Span(0, 0.0, 601.0)
    assert spans[1] == Span(1, 599.0, 1201.0)
    assert spans[-1] == Span(11, 6599.0, 6801.2)
    # 1250 s leaves a 50 s remainder, too short to be a request of its own.
    assert plan_spans(1250, seconds=600, overlap=1) == [Span(0, 0.0, 601.0), Span(1, 599.0, 1250)]
    assert len(plan_spans(1261, seconds=600, overlap=1)) == 3


def test_the_preferred_encoder_wins_and_pcm_is_the_last_resort(monkeypatch):
    from vstudio.asr import windows

    caps = Capabilities(name="c", needs_segmentation=False, segment_seconds=None, max_parallel=1,
                        returns_word_times=True, requirements="",
                        convert_to=(("libopus", ".ogg", 48_000), ("libmp3lame", ".mp3", 64_000)))
    monkeypatch.setattr(windows, "_encoders", lambda: frozenset({"libmp3lame", "aac"}))
    assert choose_format(caps) == ("libmp3lame", ".mp3", 64_000)
    monkeypatch.setattr(windows, "_encoders", lambda: frozenset())
    assert choose_format(caps) == ("pcm_s16le", ".wav", 0)


@pytest.fixture
def two_tracks(tmp_path):
    """A noise track with a known sample pattern, and a second silent track."""
    path = tmp_path / "two.mkv"
    ffmpeg("-f", "lavfi", "-i", "anoisesrc=r=16000:seed=7:d=9", "-f", "lavfi",
           "-i", "anullsrc=r=16000:cl=mono", "-t", "9", "-map", "0:a", "-map", "1:a",
           "-c:a", "flac", path)
    return path


def test_a_window_is_cut_on_the_sample_clock_of_the_chosen_track(two_tracks, tmp_path):
    assert track_duration(two_tracks, 1) == pytest.approx(9.0, abs=0.01)
    full = pcm(two_tracks, "-map", "0:a:0")
    out = encode_span(two_tracks, Span(1, 2.5, 6.0), tmp_path, track=0, fmt=("pcm_s16le", ".wav", 0))
    assert out.name == "window-0001.wav"
    assert pcm(out) == full[40000:96000]
    silent = encode_span(two_tracks, Span(2, 2.5, 6.0), tmp_path, track=1, fmt=("pcm_s16le", ".wav", 0))
    assert max(map(abs, pcm(silent))) == 0


def test_an_opus_window_starts_at_zero_and_keeps_its_length(two_tracks, tmp_path):
    out = encode_span(two_tracks, Span(0, 7.25, 9.0), tmp_path, track=0, fmt=("libopus", ".ogg", 48_000))
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_name,channels:format=start_time", "-of", "csv=p=0", str(out)],
                           check=True, capture_output=True, text=True).stdout.split()
    assert probe == ["opus,1", "0.000000"]
    assert len(pcm(out)) == 28000


def test_a_failed_encode_says_which_window(tmp_path):
    with pytest.raises(RuntimeError, match="window 3"):
        encode_span(tmp_path / "missing.m4a", Span(3, 0, 1), tmp_path, track=0,
                    fmt=("pcm_s16le", ".wav", 0))


def test_a_last_window_past_the_end_of_the_audio_is_empty(two_tracks, tmp_path):
    assert encode_span(two_tracks, Span(4, 9.5, 12.0), tmp_path, track=0,
                       fmt=("libopus", ".ogg", 48_000), last=True) is None
    assert not list(tmp_path.glob("window-0004*"))


def test_an_unreadable_last_window_with_real_bytes_is_still_sent(tmp_path, monkeypatch):
    from vstudio.asr import windows

    out = tmp_path / "window-0009.ogg"
    out.write_bytes(b"x" * 4096)
    monkeypatch.setattr(windows.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "oops"))
    assert not windows._holds_no_audio(out)
    out.write_bytes(b"x" * 100)
    assert windows._holds_no_audio(out)

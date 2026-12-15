"""Bounded concurrent requests, encoding one window ahead, and resumable results."""

import json
import threading
import time
from pathlib import Path

import pytest

from vstudio.asr.base import Capabilities, Window, Word
from vstudio.asr.dispatch import dispatch
from vstudio.asr.windows import Span


class Fake:
    capabilities = Capabilities(name="fake", needs_segmentation=False, segment_seconds=None,
                                max_parallel=2, returns_word_times=True, requirements="")

    def __init__(self, fail=(), delay=0.0):
        self.calls, self.done, self.fail, self.delay = [], [], set(fail), delay
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def transcribe(self, window, *, context, language):
        with self.lock:
            self.calls.append(window.index)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            if window.index in self.fail:
                raise RuntimeError(f"boom {window.index}")
            return f"t{window.index}", [Word(f"w{window.index}", 0.1, 0.2)], {"attempts": 1}
        finally:
            with self.lock:
                self.active -= 1
                self.done.append(window.index)


def run(tmp_path, backend, count=4, prepared=None, **options):
    spans = [Span(i, i * 10.0, i * 10.0 + 11) for i in range(count)]

    def prepare(span):
        if prepared is not None:
            prepared.append((span.index, list(backend.done)))
        path = tmp_path / f"{span.index}.ogg"
        path.write_bytes(b"x" * (span.index + 1))
        return Window(span.index, path, span.start, span.end - span.start)

    settings = dict(key=lambda span: f"k{span.index}", cache_dir=tmp_path / "cache", context="",
                    language=None, concurrency=8)
    settings.update(options)
    return dispatch(backend, spans, prepare=prepare, **settings)


def test_results_come_back_in_window_order_with_bytes_and_times(tmp_path):
    backend = Fake(delay=0.01)
    results = run(tmp_path, backend)
    assert [r.window.index for r in results] == [0, 1, 2, 3]
    assert [r.uploaded_bytes for r in results] == [1, 2, 3, 4]
    assert results[2].words == [Word("w2", 0.1, 0.2)] and results[2].extra == {"attempts": 1}
    assert backend.peak == 2, "clamped to the backend's max_parallel"


def test_encoding_runs_at_most_one_window_ahead_of_the_free_slots(tmp_path):
    prepared = []
    run(tmp_path, Fake(delay=0.05), count=6, prepared=prepared)
    # Windows 0-2 are cut before any request finishes; window 3 waits for one.
    assert all(not calls for index, calls in prepared[:3])
    assert prepared[3][1], "a fourth window was cut while two requests and one spare were pending"


def test_a_rerun_reuses_finished_windows_and_refresh_ignores_them(tmp_path):
    with pytest.raises(RuntimeError, match="1 of 4 windows failed.*boom 3"):
        run(tmp_path, Fake(fail={3}))
    backend = Fake()
    results = run(tmp_path, backend)
    assert backend.calls == [3]
    assert [r.cached for r in results] == [True, True, True, False]
    assert sum(r.uploaded_bytes for r in results) == 4
    assert results[0].window.offset == 0.0 and results[3].text == "t3"
    fresh = Fake()
    run(tmp_path, fresh, refresh=True)
    assert sorted(fresh.calls) == [0, 1, 2, 3]


def test_a_changed_key_or_damaged_entry_is_not_reused(tmp_path):
    run(tmp_path, Fake())
    cache = tmp_path / "cache"
    (cache / "k0.json").write_text("{not json")
    entry = json.loads((cache / "k1.json").read_text())
    entry["words"] = [{"text": "w", "start": "soon", "end": 1}]
    (cache / "k1.json").write_text(json.dumps(entry))
    backend = Fake()
    run(tmp_path, backend, key=lambda span: f"k{span.index}" if span.index != 3 else "other")
    assert sorted(backend.calls) == [0, 1, 3]


def test_no_new_window_is_started_after_a_failure(tmp_path):
    backend = Fake(fail={0}, delay=0.02)
    with pytest.raises(RuntimeError):
        run(tmp_path, backend, count=8)
    assert len(backend.calls) < 8


def test_an_encode_failure_stops_the_run_after_finishing_what_is_in_flight(tmp_path):
    backend = Fake(delay=0.02)

    def fails_on_two(span):
        if span.index == 2:
            raise RuntimeError("ffmpeg could not cut window 2")
        path = tmp_path / f"{span.index}.ogg"
        path.write_bytes(b"x")
        return Window(span.index, path, span.start, 1)

    spans = [Span(i, i, i + 1) for i in range(4)]
    with pytest.raises(RuntimeError, match="window 2"):
        dispatch(backend, spans, prepare=fails_on_two, key=lambda s: f"e{s.index}",
                 cache_dir=tmp_path / "c", context="", language=None, concurrency=2)
    assert sorted(backend.calls) == [0, 1]
    assert sorted(p.name for p in (tmp_path / "c").glob("*.json")) == ["e0.json", "e1.json"]


def test_nothing_waiting_for_a_slot_is_sent_after_a_failure(tmp_path):
    release = threading.Event()

    class FailWhileOthersWait(Fake):
        def transcribe(self, window, **kwargs):
            if window.index == 1:
                release.wait(2)
            if window.index == 0:
                time.sleep(0.05)
                release.set()
                raise RuntimeError("boom 0")
            return super().transcribe(window, **kwargs)

    backend = FailWhileOthersWait()
    with pytest.raises(RuntimeError, match="boom 0"):
        run(tmp_path, backend, count=5)
    assert backend.calls == [1], "window 2 was cut while the slots were full, then dropped"
    assert not list(tmp_path.glob("2.ogg"))


def test_empty_answers_are_not_cached_and_a_window_without_audio_is_not_sent(tmp_path):
    class Quiet(Fake):
        def transcribe(self, window, **kwargs):
            self.calls.append(window.index)
            return "", [], {}

    backend = Quiet()
    spans = [Span(0, 0, 10), Span(1, 9, 20)]

    def prepare(span):
        if span.index == 1:
            return None
        path = tmp_path / "0.ogg"
        path.write_bytes(b"x")
        return Window(0, path, 0, 10)

    for _ in range(2):
        results = dispatch(backend, spans, prepare=prepare, key=lambda s: f"q{s.index}",
                           cache_dir=tmp_path / "q", context="", language=None, concurrency=2)
    assert backend.calls == [0, 0] and [r.words for r in results] == [[], []]
    assert not list((tmp_path / "q").glob("*.json"))

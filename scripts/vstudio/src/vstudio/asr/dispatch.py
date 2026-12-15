"""Send windows to a backend concurrently and keep each finished result.

Windows are cut one ahead of the free request slots, so encoding overlaps the
uploads, and each is deleted once sent. Every finished window with words is
written to the cache before the run moves on, so a rerun after a failure or a
stall sends only what is missing. After the first failure no new window is
started. A window with no audio in it, past the end of a short track, is not
sent at all.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from vstudio.asr.base import Backend, Window, Word
from vstudio.asr.windows import Span


@dataclass
class Result:
    window: Window
    text: str
    words: list[Word]
    extra: dict[str, Any] = field(default_factory=dict)
    seconds: float = 0.0
    cached: bool = False
    uploaded_bytes: int = 0


def _load(path: Path, key: str) -> tuple[str, list[Word], dict[str, Any]] | None:
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if entry["key"] != key or not isinstance(entry["text"], str):
            return None
        words = []
        for row in entry["words"]:
            start, end = float(row["start"]), float(row["end"])
            if not (isinstance(row["text"], str) and math.isfinite(start) and start <= end):
                return None
            words.append(Word(row["text"], start, end, bool(row.get("repaired", False))))
        return entry["text"], words, dict(entry["extra"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _store(path: Path, key: str, text: str, words: list[Word], extra: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    temporary.write_text(json.dumps({"key": key, "text": text, "extra": extra,
                                     "words": [w.as_dict() for w in words]},
                                    ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(temporary, path)


def dispatch(
    backend: Backend,
    spans: Sequence[Span],
    *,
    prepare: Callable[[Span], Window | None],
    key: Callable[[Span], str],
    cache_dir: Path,
    context: str,
    language: str | None,
    concurrency: int,
    refresh: bool = False,
) -> list[Result]:
    limit = max(1, min(concurrency, backend.capabilities.max_parallel))
    cache_dir.mkdir(parents=True, exist_ok=True)
    results: dict[int, Result] = {}
    errors: list[tuple[int, BaseException]] = []
    lock = threading.Lock()
    slots = threading.Semaphore(limit)

    def send(window: Window, digest: str) -> None:
        try:
            size = window.path.stat().st_size
            started = time.monotonic()
            text, words, extra = backend.transcribe(window, context=context, language=language)
            elapsed = time.monotonic() - started
            words = list(words)
            if words:  # an empty answer is not worth keeping past this run
                _store(cache_dir / f"{digest}.json", digest, text, words, dict(extra))
            with lock:
                results[window.index] = Result(window, text, words, dict(extra), elapsed, False, size)
        except BaseException as exc:  # reported after the in-flight windows finish
            with lock:
                errors.append((window.index, exc))
        finally:
            window.path.unlink(missing_ok=True)
            slots.release()

    with ThreadPoolExecutor(max_workers=limit) as pool:
        for span in spans:
            digest = key(span)
            hit = None if refresh else _load(cache_dir / f"{digest}.json", digest)
            if hit is not None:
                window = Window(span.index, Path(), span.start, span.end - span.start)
                results[span.index] = Result(window, *hit, cached=True)
                continue
            with lock:
                if errors:
                    break
            try:
                window = prepare(span)
            except Exception as exc:
                with lock:
                    errors.append((span.index, exc))
                break
            if window is None:
                empty = Window(span.index, Path(), span.start, span.end - span.start)
                results[span.index] = Result(empty, "", [])
                continue
            slots.acquire()
            with lock:
                stopped = bool(errors)
            if stopped:
                slots.release()
                window.path.unlink(missing_ok=True)
                break
            pool.submit(send, window, digest)

    if errors:
        index, first = min(errors, key=lambda item: item[0])
        raise RuntimeError(
            f"{len(errors)} of {len(spans)} windows failed; finished windows are saved, so "
            f"running the same command again sends only the rest. Window {index}: {first}"
        ) from first
    return [results[span.index] for span in spans]

"""ASR backend registry and the runner that schedules them.

The runner owns everything that is the same whatever transcribes the audio:
deciding whether to cut the media, running windows concurrently, shifting word
times back onto the video's own clock, and writing the artifacts. A backend
only has to turn one piece of audio into words.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from vstudio.asr.base import Backend, Capabilities, Window, Word
from vstudio.asr.dispatch import dispatch
from vstudio.asr.seams import flatten, merge_seams
from vstudio.asr.windows import (
    ENCODING,
    MIN_WINDOW_SECONDS,
    REBASE_TO_ZERO,
    Span,
    choose_format,
    encode_span,
    plan_spans,
    track_duration,
)
from vstudio.cues import join_words
from vstudio.media import extract_chunks, format_timestamp, media_duration, run

_BACKENDS: dict[str, Callable[[], Backend]] = {}


def register(name: str, factory: Callable[[], Backend]) -> None:
    _BACKENDS[name] = factory


def _load_mai() -> Backend:
    from vstudio.asr.mai import MaiBackend

    return MaiBackend()


def _load_qwen_local() -> Backend:
    from vstudio.asr.qwen_local import QwenLocalBackend

    return QwenLocalBackend()


register("mai", _load_mai)
register("qwen-local", _load_qwen_local)


def backend_names() -> list[str]:
    return sorted(_BACKENDS)


def load_backend(name: str) -> Backend:
    try:
        factory = _BACKENDS[name]
    except KeyError:
        raise RuntimeError(
            f"unknown ASR provider {name!r}; available: {', '.join(backend_names())}"
        ) from None
    return factory()


def extract_audio(
    media: Path,
    target: Path,
    *,
    track: int = 0,
    capabilities: Capabilities | None = None,
) -> Path:
    """The chosen audio track, ready to hand to the backend.

    A track already in a codec the backend accepts, and not encoded more richly
    than speech recognition can use, is copied: a fraction of the bytes and one
    generation of loss fewer than decoding and re-encoding it. Anything else is
    converted once, to a bitrate comfortably above what the recogniser needs.

    The track is named explicitly rather than left to ffmpeg's default, which
    on a file carrying a dub or a commentary is not necessarily the programme.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    accepted = dict(capabilities.accepts_codecs) if capabilities else {}
    suffix = accepted.get(_track_codec(media, track)) if accepted else None
    if suffix:
        copied = target.with_suffix(suffix)
        if _copy_track(media, copied, track) and _acceptable_copy(copied, capabilities):
            return copied
        copied.unlink(missing_ok=True)

    for convert in (capabilities.convert_to if capabilities else ()):
        if _convert(media, target, track, convert):
            return target.with_suffix(convert[1])
    # Mono PCM needs no optional encoder, so it is what is left when every
    # preferred one is missing from this ffmpeg build.
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(media),
         "-map", f"0:a:{track}", "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", str(target)])
    return target


def _convert(media: Path, target: Path, track: int, convert: tuple[str, str, int]) -> bool:
    codec, extension, bitrate = convert
    out = target.with_suffix(extension)
    try:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(media),
             "-map", f"0:a:{track}", "-vn", "-af", REBASE_TO_ZERO,
             "-c:a", codec, "-b:a", str(bitrate), str(out)])
    except subprocess.CalledProcessError:
        out.unlink(missing_ok=True)
        return False
    return out.is_file() and out.stat().st_size > 0


def _copy_track(media: Path, target: Path, track: int) -> bool:
    """Remux one track without touching its samples. False if it will not go."""
    try:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(media),
             "-map", f"0:a:{track}", "-vn", "-c:a", "copy", str(target)])
    except subprocess.CalledProcessError:
        return False  # not every codec remuxes into every container
    return target.is_file() and target.stat().st_size > 0


def _acceptable_copy(copied: Path, capabilities: Capabilities | None) -> bool:
    """Whether to keep the copy, judged on what it actually came out as.

    The bitrate is measured from the remuxed file rather than read from the
    source, because a container often declares nothing: Matroska stores Opus
    with no bit_rate at all, and guessing high would convert every web video
    for no reason.
    """
    if capabilities is None:
        return True
    if capabilities.max_upload_bytes and copied.stat().st_size > capabilities.max_upload_bytes:
        return False
    if copied.suffix == ".ogg" and _start_time(copied) != 0.0:
        return False
    ceiling = capabilities.passthrough_max_bitrate
    if not ceiling:
        return True
    seconds = media_duration(copied)
    if seconds <= 0:
        return True
    return (copied.stat().st_size * 8 / seconds) <= ceiling


def _track_codec(media: Path, track: int) -> str:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", f"a:{track}",
         "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(media)],
        text=True, capture_output=True, check=False,
    )
    return (result.stdout or "").strip().splitlines()[0] if result.stdout.strip() else ""


def _start_time(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=start_time",
         "-of", "default=nw=1:nk=1", str(path)],
        text=True, capture_output=True, check=False,
    )
    try:
        return float((result.stdout or "").strip().splitlines()[0])
    except (IndexError, ValueError):
        return 0.0


def plan_windows(
    audio: Path,
    work_dir: Path,
    capabilities: Capabilities,
    *,
    split_seconds: int | None = None,
) -> list[Window]:
    """Cut the audio when the backend needs it or the caller asked for it."""
    duration = media_duration(audio)
    seconds = capabilities.segment_seconds if capabilities.needs_segmentation else split_seconds
    if not seconds and capabilities.max_whole_file_seconds and duration > capabilities.max_whole_file_seconds:
        # The backend would rather take the whole file, but this one is past
        # what it accepts, and a refused request loses more than a seam does.
        seconds = int(capabilities.max_whole_file_seconds)
    if not seconds:
        return [Window(0, audio, 0.0, duration)]
    pieces = extract_chunks(audio, work_dir, chunk_seconds=seconds)
    windows: list[Window] = []
    cursor = 0.0
    for index, piece in enumerate(pieces):
        duration = media_duration(piece)
        windows.append(Window(index, piece, cursor, duration))
        cursor += duration
    return windows


def _run_windows(
    backend: Backend,
    windows: list[Window],
    *,
    context: str,
    language: str | None,
    concurrency: int,
) -> list[tuple[str, list[Word], dict[str, Any], float]]:
    batch = getattr(backend, "transcribe_all", None)
    if batch is not None:
        started = time.monotonic()
        results = batch(windows, context=context, language=language)
        elapsed = (time.monotonic() - started) / max(1, len(windows))
        return [(t, list(w), e, elapsed) for t, w, e in results]

    def one(window: Window):
        started = time.monotonic()
        text, words, extra = backend.transcribe(window, context=context, language=language)
        return text, list(words), extra, time.monotonic() - started

    workers = max(1, min(concurrency, backend.capabilities.max_parallel, len(windows)))
    if workers == 1:
        return [one(w) for w in windows]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, windows))


def transcribe(
    media: Path,
    out_dir: Path,
    *,
    provider: str,
    title: str,
    context: str = "",
    language: str | None = None,
    concurrency: int | None = None,
    split_seconds: int | None = None,
    whole_file: bool = False,
    refresh: bool = False,
    track: int = 0,
) -> dict[str, Any]:
    """Transcribe one media file and write words.json and transcript.md."""
    backend = load_backend(provider)
    if split_seconds is not None and split_seconds < MIN_WINDOW_SECONDS:
        raise RuntimeError(f"--split-seconds must be at least {MIN_WINDOW_SECONDS}")
    windowed = backend.capabilities.window_seconds is not None
    if (whole_file or refresh) and not windowed:
        raise RuntimeError(f"--whole-file and --refresh apply to providers that send windows, not {provider}")
    backend.preflight()
    out_dir.mkdir(parents=True, exist_ok=True)
    run_with = _transcribe_windows if windowed else _transcribe_track
    payload, segments = run_with(
        backend, media, out_dir / "work", context=context, language=language,
        concurrency=concurrency or backend.capabilities.max_parallel, split_seconds=split_seconds,
        whole_file=whole_file, refresh=refresh, track=track,
    )
    if not payload["words"]:
        raise RuntimeError(
            f"{provider} returned no words. Check that the media has audible speech, the "
            f"--audio-track choice, and that {backend.capabilities.requirements} is satisfied."
        )
    payload = {"provider": provider, "audio_track": track, **payload, "context": context,
               "word_count": len(payload["words"])}
    payload["words"] = [{"index": i, **w} for i, w in enumerate(payload["words"])]
    (out_dir / "words.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [f"# Transcript: {title}", "", f"ASR hotwords: {context}", ""]
    for start, end, text in segments:
        lines.append(f"[{format_timestamp(start)}–{format_timestamp(end)}] {text}")
    (out_dir / "transcript.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return payload


def _cache_key(backend: Backend, media: Path, track: int, span: Span,
               fmt: tuple[str, str, int], context: str, language: str | None) -> str:
    """Same source, window, encoding and request options give the same answer."""
    info = media.stat()
    material = [getattr(backend, "cache_tag", backend.capabilities.name), str(media.resolve()),
                info.st_size, info.st_mtime_ns, track, round(span.start, 6), round(span.end, 6),
                list(fmt), list(ENCODING), context, language]
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()


def _transcribe_windows(backend: Backend, media: Path, work_dir: Path, *, context: str,
                        language: str | None, concurrency: int, split_seconds: int | None,
                        whole_file: bool, refresh: bool, track: int):
    caps = backend.capabilities
    timings: dict[str, float] = {}
    started = time.monotonic()
    duration = track_duration(media, track)
    seconds = None if whole_file else (split_seconds or caps.window_seconds)
    spans = plan_spans(duration, seconds=seconds, overlap=caps.window_overlap)
    longest = max(span.end - span.start for span in spans)
    if caps.max_whole_file_seconds and longest >= caps.max_whole_file_seconds:
        raise RuntimeError(f"a {longest:.0f}s request is over the {caps.max_whole_file_seconds:.0f}s "
                           f"{caps.name} accepts; drop --whole-file or use a shorter --split-seconds")
    fmt = choose_format(caps)
    timings["plan"] = round(time.monotonic() - started, 3)

    encoding: list[float] = []
    work_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir=work_dir, prefix="windows-") as scratch:
        def prepare(span: Span) -> Window | None:
            began = time.monotonic()
            path = encode_span(media, span, Path(scratch), track=track, fmt=fmt,
                               last=span is spans[-1])
            encoding.append(time.monotonic() - began)
            return path and Window(span.index, path, span.start, span.end - span.start)

        results = dispatch(
            backend, spans, prepare=prepare, cache_dir=work_dir / "cache",
            key=lambda span: _cache_key(backend, media, track, span, fmt, context, language),
            context=context, language=language, concurrency=concurrency, refresh=refresh,
        )
    timings["transcribe"] = round(time.monotonic() - started, 3)
    timings["encode"] = round(sum(encoding), 3)

    started = time.monotonic()
    groups = merge_seams([[w.shifted(r.window.offset) for w in r.words] for r in results],
                         [span.index * seconds for span in spans[1:]], caps.window_overlap)
    words = [w.as_dict() for w in flatten(groups)]
    timings["merge"] = round(time.monotonic() - started, 3)

    cores = [(span.index * seconds if span.index else 0.0,
              (span.index + 1) * seconds if span is not spans[-1] else duration) for span in spans] \
        if seconds else [(0.0, duration)]
    segments = [(start, end, join_words([w.as_dict() for w in group]))
                for (start, end), group in zip(cores, groups)]
    windows = [
        {"index": r.window.index, "start": round(r.window.offset, 3),
         "duration": round(r.window.duration, 3), "words": len(group),
         "seconds": round(r.seconds, 3), "cached": r.cached, "bytes": r.uploaded_bytes,
         "attempts": 0 if r.cached else r.extra.get("attempts", 1)}
        for r, group in zip(results, groups)
    ]
    # A window of music or silence has no locale, and its language is only a default.
    detected = next((str(r.extra.get("language") or "") for r in results if r.extra.get("locale")), "")
    return {
        "uploaded_format": fmt[1].lstrip("."),
        "uploaded_bytes": sum(r.uploaded_bytes for r in results),
        "cache_hits": sum(r.cached for r in results),
        "window_seconds": seconds,
        "language": detected,
        "duration": round(duration, 3),
        "windows": windows,
        "timings": timings,
        "words": words,
    }, segments


def _transcribe_track(backend: Backend, media: Path, work_dir: Path, *, context: str,
                      language: str | None, concurrency: int, split_seconds: int | None,
                      track: int, **_unused):
    timings: dict[str, float] = {}
    started = time.monotonic()
    audio = extract_audio(media, work_dir / "audio.wav", track=track,
                          capabilities=backend.capabilities)
    timings["extract_audio"] = round(time.monotonic() - started, 3)

    started = time.monotonic()
    windows = plan_windows(audio, work_dir, backend.capabilities, split_seconds=split_seconds)
    timings["plan_windows"] = round(time.monotonic() - started, 3)

    started = time.monotonic()
    results = _run_windows(
        backend, windows, context=context, language=language, concurrency=concurrency
    )
    timings["transcribe"] = round(time.monotonic() - started, 3)

    words: list[dict[str, Any]] = []
    segments: list[tuple[float, float, str]] = []
    detected = ""
    per_window: list[dict[str, Any]] = []
    for window, (text, window_words, extra, elapsed) in zip(windows, results):
        detected = detected or str(extra.get("language") or "")
        words.extend(word.shifted(window.offset).as_dict() for word in window_words)
        segments.append((window.offset, window.offset + window.duration, text))
        per_window.append(
            {
                "index": window.index,
                "start": round(window.offset, 3),
                "duration": round(window.duration, 3),
                "words": len(window_words),
                "seconds": round(elapsed, 3),
            }
        )
    return {
        "uploaded_format": audio.suffix.lstrip("."),
        "uploaded_bytes": audio.stat().st_size,
        "cache_hits": 0,
        "language": detected,
        "duration": round(sum(w.duration for w in windows), 3),
        "windows": per_window,
        "timings": timings,
        "words": words,
    }, segments

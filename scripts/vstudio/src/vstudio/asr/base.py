"""The contract every ASR backend implements.

A backend answers two questions the runner needs before it starts: can it take
a whole media file, and does it return word-level times. Everything else about
scheduling, offsetting and writing artifacts belongs to the runner, so adding a
backend means writing one class and one registry entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float
    # True when the time was interpolated rather than measured. A long run of
    # these means the aligner collapsed, which verify reports as a warning.
    repaired: bool = False

    def shifted(self, offset: float) -> "Word":
        return Word(
            self.text, round(self.start + offset, 6), round(self.end + offset, 6), self.repaired
        )

    def as_dict(self) -> dict[str, Any]:
        row = {"text": self.text, "start": self.start, "end": self.end}
        if self.repaired:
            row["repaired"] = True
        return row


@dataclass(frozen=True)
class Window:
    """One unit of audio handed to the backend."""

    index: int
    path: Path
    offset: float
    duration: float


@dataclass(frozen=True)
class Capabilities:
    name: str
    # True when the backend cannot accept a whole file and the runner must cut
    # the audio first. The local Qwen model has a context limit and needs
    # 45-second pieces. MAI is cut by window_seconds below instead.
    needs_segmentation: bool
    # Seconds per piece when the runner cuts. Ignored when it does not.
    segment_seconds: int | None
    # Concurrent windows the backend tolerates. A cloud endpoint takes several;
    # a single local GPU takes one.
    max_parallel: int
    # False when the backend returns text only and a forced aligner has to run
    # afterwards to recover word times.
    returns_word_times: bool
    # Human-readable statement of what must be installed or configured.
    requirements: str
    # True when cutting the audio costs accuracy at the seams, so the runner
    # only splits a whole-file backend when asked explicitly.
    prefers_whole_file: bool = True
    # Longest single request the backend will take. Above this the runner cuts
    # even though the backend would rather it did not, because a refused or
    # timed-out request loses the whole job and a seam loses a word.
    max_whole_file_seconds: float | None = None
    # Codecs the backend takes as they are, mapped to the container extension
    # to copy them into. A track already in one of these is handed over without
    # being decoded and re-encoded, which is both smaller and one generation of
    # loss fewer. Empty means every track is converted.
    accepts_codecs: tuple[tuple[str, str], ...] = ()
    # Above this bitrate a copy is no longer the cheap option: the track is
    # carrying detail the recogniser cannot use, and converting it is smaller
    # without costing anything that matters for speech.
    passthrough_max_bitrate: int | None = None
    # (encoder, container extension, bitrate) candidates for everything not
    # copied, tried in order. More than one because the preferred encoder is
    # optional in some ffmpeg builds, and falling all the way back to PCM would
    # turn a 9 MB upload into 165 MB.
    convert_to: tuple[tuple[str, str, int], ...] = ()
    # A copy larger than this is converted regardless, so a lossless
    # multichannel track cannot blow past what the endpoint accepts.
    max_upload_bytes: int | None = None
    # A backend with a window length takes compressed windows cut straight
    # from the source and transcribed at once, padded by the overlap at each
    # seam. None keeps the single-track path above.
    window_seconds: int | None = None
    window_overlap: float = 0.0
    extras: tuple[str, ...] = field(default_factory=tuple)


class Backend(Protocol):
    capabilities: Capabilities

    def preflight(self) -> None:
        """Raise RuntimeError with an actionable message if unusable."""

    def transcribe(
        self,
        window: Window,
        *,
        context: str,
        language: str | None,
    ) -> tuple[str, Sequence[Word], dict[str, Any]]:
        """Return (text, words, extra) for one window, times relative to it."""

    # Optional. `report(live=...)` adds backend detail to `vstudio doctor`;
    # `transcribe_all(windows, ...)` replaces per-window scheduling for a
    # backend that has to batch, such as one that loads two models in turn.

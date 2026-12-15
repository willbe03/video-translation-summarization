"""Plan overlapping windows over one audio track and cut each from the source.

A long recording goes up as several windows transcribed at the same time,
which is much faster than one request and keeps a failure to one window. Each
window is decoded straight from the source with an exact seek, so no whole
track is converted first, and encoded once in the backend's preferred format.
"""

from __future__ import annotations

import functools
import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

from vstudio.asr.base import Capabilities

# A remainder shorter than this share of a window joins the last window rather
# than becoming a request of its own: a minute for ten-minute windows.
MIN_TAIL = 0.1

# An Ogg Opus file whose first sample is not at time zero is refused by MAI and
# by libsndfile alike as "Supported file format but file is malformed", and
# ffmpeg leaves such an offset on some tracks it encodes. Every conversion is
# rebased to zero, padding or trimming the start so word times stay on the
# video clock.
REBASE_TO_ZERO = "aresample=async=1:first_pts=0"
# Shorter windows put more of the audio near a seam, and two seams closer than
# their overlaps would cut into each other.
MIN_WINDOW_SECONDS = 30
# Part of every cached window's key, so a change to how windows are encoded is
# never answered from results made the old way.
ENCODING = ("mono", 16000, REBASE_TO_ZERO, "vbr=constrained", "compression_level=3")


@dataclass(frozen=True)
class Span:
    """Where one window starts and ends on the source clock, padding included."""

    index: int
    start: float
    end: float


def plan_spans(duration: float, *, seconds: float | None, overlap: float) -> list[Span]:
    """Windows whose cores are [i*seconds, (i+1)*seconds), padded at each seam."""
    if not seconds or duration <= seconds * (1 + MIN_TAIL):
        return [Span(0, 0.0, duration)]
    count = math.ceil(duration / seconds - MIN_TAIL)
    return [
        Span(i, 0.0 if i == 0 else i * seconds - overlap,
             duration if i == count - 1 else (i + 1) * seconds + overlap)
        for i in range(count)
    ]


def track_duration(media: Path, track: int) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", f"a:{track}", "-show_entries",
         "stream=duration:format=duration", "-of", "json", str(media)],
        text=True, capture_output=True, check=False,
    )
    try:
        payload = json.loads(result.stdout or "{}")
        streams = payload.get("streams") or []
        if not streams:
            raise ValueError
        value = streams[0].get("duration") or payload["format"]["duration"]
        return float(value)
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"cannot read the length of audio track {track} in {media}") from None


@functools.lru_cache(maxsize=1)
def _encoders() -> frozenset[str]:
    listing = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             text=True, capture_output=True, check=False).stdout
    return frozenset(line.split()[1] for line in listing.splitlines()
                     if line.startswith(" A") and len(line.split()) > 1)


def choose_format(capabilities: Capabilities) -> tuple[str, str, int]:
    """(encoder, extension, bitrate): the first preference this ffmpeg has, else PCM."""
    for codec, extension, bitrate in capabilities.convert_to:
        if codec in _encoders():
            return codec, extension, bitrate
    return "pcm_s16le", ".wav", 0


def encode_span(media: Path, span: Span, out_dir: Path, *, track: int,
                fmt: tuple[str, str, int], last: bool = False) -> Path | None:
    """The window as a file, or None when the last window holds no audio: a
    container can outlast its audio track, and its length is what was planned."""
    codec, extension, bitrate = fmt
    out = out_dir / f"window-{span.index:04d}{extension}"
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{span.start:.6f}", "-t", f"{span.end - span.start:.6f}", "-i", str(media),
        "-map", f"0:a:{track}", "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", "16000",
        "-af", REBASE_TO_ZERO, "-c:a", codec,
    ]
    if bitrate:
        command += ["-b:a", str(bitrate)]
    if codec == "libopus":
        command += ["-vbr", "constrained", "-compression_level", "3"]
    result = subprocess.run([*command, str(out)], text=True, capture_output=True, check=False)
    if result.returncode or not out.is_file() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg could not cut window {span.index} "
                           f"({span.start:.1f}-{span.end:.1f}s): {result.stderr.strip()[-300:]}")
    if last and _holds_no_audio(out):
        out.unlink()
        return None
    return out


def _holds_no_audio(path: Path) -> bool:
    """ffprobe cannot read a window with no samples in it at all, so a failed
    probe counts as empty only for a file no bigger than its headers."""
    result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                             "-of", "csv=p=0", str(path)], text=True, capture_output=True, check=False)
    try:
        return float(result.stdout.strip()) < 0.05
    except ValueError:
        return path.stat().st_size < 512

"""MAI-Transcribe ASR provider (MAI-Transcribe-2.5 unless set otherwise).

MAI-Transcribe is served through the Azure Speech Fast Transcription API
(``speechtotext/transcriptions:transcribe`` with ``enhancedMode``), not as a
deployable Foundry model. It returns per-word ``offsetMilliseconds`` and
``durationMilliseconds`` when ``modelOptions.timestamps = "word"`` is set, so a
single call replaces the separate local Qwen3-ASR + Qwen3-ForcedAligner pass.

Credentials are read from the environment so they inherit into the ``uv run``
subprocess from the Hermes session that launched it: ``MAI_SPEECH_KEY`` and
``MAI_SPEECH_REGION`` (with ``AZURE_SPEECH_KEY`` / ``AZURE_SPEECH_REGION`` as
fallbacks). Chunks are transcribed in parallel over plain HTTPS, so this path
scales with video length instead of saturating a single GPU.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Sequence

API_VERSION = "2025-10-15"
# Azure Speech rejects a phraseList keyword longer than this.
MAX_KEYWORD_CHARS = 50
# Which MAI model transcribes. MAI-Transcribe-2.5 covers 65 languages to 2's 60
# and takes keyword lists up to 10,000 words; on a long Mandarin talk the two
# agreed within 1.4 percent of characters at the same speed. MAI-Transcribe-2
# stays available as a setting.
MAI_MODEL_NAME = "MAI-Transcribe-2.5"
MODEL_ENV = "VSTUDIO_MAI_MODEL"


def model_name() -> str:
    name = os.environ.get(MODEL_ENV, "").strip() or MAI_MODEL_NAME
    if not re.fullmatch(r"MAI-Transcribe-\d+(?:\.\d+)?", name):
        raise RuntimeError(f"{MODEL_ENV}={name!r} is not a MAI-Transcribe model, such as "
                           f"MAI-Transcribe-2 or MAI-Transcribe-2.5")
    return name
# Measured on Mandarin speech against PCM: identical text at 48 kbps mono Opus,
# a fifth of the bytes, which is what a slow uplink notices.
OPUS_BITRATE = 48_000
SECONDS_PER_MS = 0.001

_LANG_NAMES = {
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "it": "Italian",
    "ru": "Russian",
    "pt": "Portuguese",
}


def _env(first: str, second: str) -> str | None:
    return os.environ.get(first) or os.environ.get(second)


def mai_region() -> str:
    return _env("MAI_SPEECH_REGION", "AZURE_SPEECH_REGION") or "westus"


def mai_endpoint() -> str:
    return (
        f"https://{mai_region()}.api.cognitive.microsoft.com/"
        f"speechtotext/transcriptions:transcribe"
    )


def mai_api_key() -> str:
    key = _env("MAI_SPEECH_KEY", "AZURE_SPEECH_KEY")
    if not key:
        raise RuntimeError(
            "MAI-Transcribe needs a Speech key. Set MAI_SPEECH_KEY (or AZURE_SPEECH_KEY) "
            "and MAI_SPEECH_REGION (or AZURE_SPEECH_REGION) in the Hermes environment."
        )
    return key


def _definition(*, phrases: Sequence[str], locale: str | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enhancedMode": {
            "enabled": True,
            "model": model_name(),
            "modelOptions": {
                "timestamps": "word",
                "transcribeStyle": "clean",
            },
        }
    }
    if phrases:
        payload["phraseList"] = {"phrases": list(phrases)}
    if locale:
        payload["locales"] = [locale]
    return payload


class _MaiError(RuntimeError):
    pass


# Bound idle time using both the actual encoded size and the speech duration.
# The socket timeout bounds idle time, not the whole request: an upload that
# keeps sending never trips it, and the long idle stretch is the server
# transcribing after the upload, which grows with the audio's length. A twenty
# minute track came back in under eighteen seconds including the upload, so
# about 0.015 s of idle per second of audio; 0.03 s doubles that, on top of a
# fixed minute. The size term keeps the old allowance for a slow link.
# A stalled twenty minute request used to sit out about 150 s and then fail the
# stage; now it waits about 95 s and is retried once. A two hour file gets about
# 275 s, close to the old allowance.
BASE_TIMEOUT_SECONDS = 60
SECONDS_PER_MEGABYTE = 0.5
SECONDS_PER_AUDIO_SECOND = 0.03
MAX_TIMEOUT_SECONDS = 3600
# A timed-out POST has to be uploaded and billed again, so a stall is retried
# once; a second stall is reported rather than repeated.
MAX_TIMEOUT_RETRIES = 1
_RETRY_STATUS = (429, 502, 503, 504)


# The endpoint reads the declared type, so a copied Opus track announced as
# audio/wav is rejected rather than transcribed.
_CONTENT_TYPES = {
    ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".flac": "audio/flac",
}


def content_type(audio: Path) -> str:
    return _CONTENT_TYPES.get(audio.suffix.lower(), "application/octet-stream")


def request_timeout(size_bytes: int, duration_seconds: float | None = None) -> int:
    """Idle time to allow one request: the larger of the upload and transcription terms."""
    megabytes = size_bytes / (1024 * 1024)
    by_size = BASE_TIMEOUT_SECONDS + megabytes * SECONDS_PER_MEGABYTE
    by_audio = BASE_TIMEOUT_SECONDS + (duration_seconds or 0.0) * SECONDS_PER_AUDIO_SECOND
    return int(min(MAX_TIMEOUT_SECONDS, max(by_size, by_audio)))


def transcribe_audio(
    audio: Path,
    *,
    phrases: Sequence[str] = (),
    locale: str | None = None,
    timeout_s: int | None = None,
    max_retries: int = 3,
    duration_s: float | None = None,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Transcribe a single audio file and return the full MAI JSON response.

    Retries transient HTTP 429 (throttle) and 503 (busy) responses, connection
    failures, and requests that time out waiting for a response, with
    exponential backoff so parallel chunk transcription stays robust. A read
    timeout surfaces as TimeoutError rather than URLError, so it needs its own
    clause or one stalled request fails the whole stage.
    """
    import http.client
    import ssl
    import time

    endpoint = mai_endpoint()
    if timeout_s is None:
        timeout_s = request_timeout(audio.stat().st_size, duration_s)
    key = mai_api_key()
    boundary = "--hermes-mai-boundary-" + os.urandom(8).hex()
    definition = json.dumps(_definition(phrases=phrases, locale=locale), ensure_ascii=False)
    audio_bytes = audio.read_bytes()

    body = bytearray()
    body += f"--{boundary}\r\n".encode("utf-8")
    body += b'Content-Disposition: form-data; name="definition"\r\n'
    body += b"Content-Type: application/json\r\n\r\n"
    body += definition.encode("utf-8")
    body += b"\r\n"
    body += f"--{boundary}\r\n".encode("utf-8")
    body += (
        f'Content-Disposition: form-data; name="audio"; filename="audio{audio.suffix}"\r\n'
    ).encode("utf-8")
    body += f"Content-Type: {content_type(audio)}\r\n\r\n".encode("utf-8")
    body += audio_bytes
    body += f"\r\n--{boundary}--\r\n".encode("utf-8")

    quoted_endpoint = f"{endpoint}?api-version={urllib.parse.quote(API_VERSION)}"

    last_error: Exception | None = None
    timeouts = 0
    for attempt in range(max_retries + 1):
        if stats is not None:
            stats["attempts"] = attempt + 1
        request = urllib.request.Request(
            quoted_endpoint,
            data=bytes(body),
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Ocp-Apim-Subscription-Key": key,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw = response.read()
            break
        except urllib.error.HTTPError as exc:
            if exc.code in _RETRY_STATUS and attempt < max_retries:
                last_error = exc
                time.sleep(2 ** attempt)
                continue
            detail = exc.read().decode("utf-8", errors="replace")
            raise _MaiError(f"MAI-Transcribe HTTP {exc.code}: {detail[:1000]}") from exc
        except urllib.error.URLError as exc:
            last_error = exc
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise _MaiError(f"MAI-Transcribe request failed: {exc}") from exc
        except TimeoutError as exc:
            last_error = exc
            timeouts += 1
            if attempt < max_retries and timeouts <= MAX_TIMEOUT_RETRIES:
                time.sleep(2 ** attempt)
                continue
            raise _MaiError(
                f"MAI-Transcribe timed out {timeouts} time(s) waiting {timeout_s}s for a "
                f"response ({attempt + 1} attempt(s) in all): {exc}"
            ) from exc
        except (ConnectionError, ssl.SSLError, http.client.HTTPException) as exc:
            last_error = exc
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise _MaiError(
                f"MAI-Transcribe request failed after {attempt + 1} attempts: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
    else:
        raise _MaiError(f"MAI-Transcribe throttled: {last_error}")

    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict) and data.get("error"):
        raise _MaiError(f"MAI-Transcribe error: {data['error']}")
    return data


def extract_words(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten MAI phrases into the downstream ``{text, start_time, end_time}`` shape (seconds)."""
    words: list[dict[str, Any]] = []
    for phrase in payload.get("phrases", []):
        for word in phrase.get("words", []):
            text = str(word.get("text", "")).strip()
            if not text:
                continue
            offset_ms = int(word.get("offsetMilliseconds") or 0)
            duration_ms = int(word.get("durationMilliseconds") or 0)
            words.append(
                {
                    "text": text,
                    "start_time": round(offset_ms * SECONDS_PER_MS, 6),
                    "end_time": round((offset_ms + duration_ms) * SECONDS_PER_MS, 6),
                }
            )
    return words


def combined_phrase_text(payload: dict[str, Any]) -> str:
    phrases = payload.get("combinedPhrases") or payload.get("phrases") or []
    return "".join(str(item.get("text", "")) for item in phrases).strip()


def detected_language(payload: dict[str, Any]) -> str:
    for phrase in payload.get("phrases") or []:
        locale = phrase.get("locale")
        if locale:
            return str(locale)
    return ""


def _map_language_name(payload: dict[str, Any]) -> str:
    code = detected_language(payload).split("-")[0].lower()
    return _LANG_NAMES.get(code, code.capitalize() or "English")


def _phrases_from_context(context: str) -> list[str]:
    """Turn the '-context' string into a phraseList for keyword biasing."""
    terms: list[str] = []
    if not context:
        return terms
    lower = context.casefold()
    for marker in ("vocabulary:", "terms:", "names:"):
        idx = lower.find(marker)
        if idx != -1:
            tail = context[idx + len(marker):]
            for delimiter in (", topic", " topic", "."):
                cut = tail.find(delimiter)
                if cut != -1:
                    tail = tail[:cut]
                    break
            terms = [piece.strip() for piece in tail.split(",") if piece.strip()]
            break
    if not terms:
        terms = [t.strip() for t in context.replace(";", ",").split(",") if len(t.strip()) >= 2]
    seen: list[str] = []
    for term in terms:
        # Azure 400s the whole job on an over-long keyword, so drop rather than
        # truncate: a clipped phrase is not the word anyone said.
        if term not in seen and 2 <= len(term) <= MAX_KEYWORD_CHARS:
            seen.append(term)
    return seen[:20]


def _media_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True, capture_output=True, check=True,
    )
    return float(result.stdout.strip())


# --- Backend ---

from vstudio.asr.base import Backend, Capabilities, Window, Word  # noqa: E402


class MaiBackend:
    capabilities = Capabilities(
        name="mai",
        needs_segmentation=False,
        segment_seconds=None,
        # Six concurrent 80-second requests finished in 1.3 s with no 429,
        # against 1.9 s for four and 2.8 s for two.
        max_parallel=6,
        returns_word_times=True,
        requirements="MAI_SPEECH_KEY and MAI_SPEECH_REGION in the environment",
        prefers_whole_file=False,
        # REST 2025-10-15 specifies <2 hours and <250 MB. Normal requests
        # are much shorter; these ceilings also apply to manual overrides.
        max_whole_file_seconds=7200,
        # The model rejects AAC in MP4 or ADTS and Opus in WebM ("Format not
        # recognised"); Ogg Opus, MP3, FLAC and PCM WAV transcribe. So every
        # window is encoded, and the fallbacks cover ffmpeg builds without libopus.
        convert_to=(("libopus", ".ogg", OPUS_BITRATE), ("libmp3lame", ".mp3", 64_000)),
        max_upload_bytes=250_000_000,
        # Response time grows with the audio, so ten-minute windows sent six at
        # a time beat one long request. A one-second overlap lets the seam be
        # matched instead of guessed.
        window_seconds=600,
        window_overlap=1.0,
    )

    @property
    def cache_tag(self) -> str:
        """Cached window results are reused only for the same model and options."""
        return f"{model_name()}/{API_VERSION}/words/clean"

    def preflight(self) -> None:
        mai_api_key()
        model_name()

    def report(self, *, live: bool = False) -> dict[str, Any]:
        """Extra detail for doctor. `live` spends one short request proving the
        endpoint answers, which is the only way to catch a stale key."""
        detail: dict[str, Any] = {"region": mai_region(), "model": model_name()}
        if not live:
            return detail
        import tempfile
        from vstudio.media import synth_probe_clip

        with tempfile.TemporaryDirectory() as scratch:
            clip = synth_probe_clip(Path(scratch) / "probe.wav")
            try:
                transcribe_audio(clip, timeout_s=60, max_retries=0)
                detail["endpoint_answered"] = True
            except RuntimeError as exc:
                detail["endpoint_answered"] = False
                detail["endpoint_error"] = str(exc)[:200]
        return detail

    def transcribe(self, window, *, context, language):
        if (window.duration >= self.capabilities.max_whole_file_seconds
                or window.path.stat().st_size >= self.capabilities.max_upload_bytes):
            raise RuntimeError("MAI upload too large; use a shorter --split-seconds interval")
        stats: dict[str, Any] = {}
        payload = transcribe_audio(
            window.path,
            phrases=_phrases_from_context(context),
            locale=language,
            duration_s=window.duration, stats=stats,
        )
        words = [
            Word(w["text"], w["start_time"], w["end_time"]) for w in extract_words(payload)
        ]
        return (
            combined_phrase_text(payload),
            words,
            {**stats, "locale": detected_language(payload), "language": _map_language_name(payload)},
        )

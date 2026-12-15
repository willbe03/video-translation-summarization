from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from vstudio.jobs import bilibili_en_fallback_enabled

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mkv", ".flv", ".mov", ".m4v"}


@dataclass(frozen=True)
class StreamChoice:
    stream_id: str
    height: int
    quality: str


def run(command: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=True,
        text=True,
        capture_output=capture,
    )


def ffmpeg_filter_listing_has(listing: str, filter_name: str) -> bool:
    pattern = rf"^\s*[.A-Z|]{{2,3}}\s+{re.escape(filter_name)}\s+"
    return any(re.match(pattern, line) for line in listing.splitlines())


def resolve_ass_ffmpeg() -> str:
    candidates = [
        "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
        "/usr/local/opt/ffmpeg-full/bin/ffmpeg",
        shutil.which("ffmpeg"),
    ]
    checked: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in checked or not Path(candidate).is_file():
            continue
        checked.add(candidate)
        result = subprocess.run(
            [candidate, "-hide_banner", "-filters"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0 and ffmpeg_filter_listing_has(result.stdout, "ass"):
            return candidate
    raise RuntimeError(
        "no FFmpeg binary with the libass 'ass' filter was found; install ffmpeg-full or add it to PATH"
    )


def you_get_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "vstudio.youget_runner", *args]


def canonical_url(url: str) -> str:
    """Both Bilibili page paths refer to the same video and part."""
    return re.sub(r"^(https?://(?:[\w-]+\.)*bilibili\.com)/en/video/", r"\1/video/",
                  url, count=1, flags=re.IGNORECASE)


def is_bilibili_video_url(url: str) -> bool:
    return bool(re.match(r"https?://(?:[\w-]+\.)*(?:bilibili\.com/video/|b23\.tv/|bili2233\.cn/)",
                         url, flags=re.IGNORECASE))


def stream_height(stream_id: str, info: dict[str, Any]) -> int:
    if info.get("height"):
        return int(info["height"])
    quality = str(info.get("quality", ""))
    candidates = re.findall(r"(?<!\d)(\d{3,4})\s*[pP](?!\w)|[xX](\d{3,4})(?!\d)", quality)
    heights = [int(a or b) for a, b in candidates]
    if heights:
        return max(heights)
    id_matches = re.findall(r"(?<!\d)(\d{3,4})(?:[pP]|-)", stream_id)
    return max((int(value) for value in id_matches), default=0)


def choose_stream(metadata: dict[str, Any], max_height: int = 720) -> StreamChoice:
    streams = metadata.get("streams") or {}
    if not streams:
        raise RuntimeError("you-get did not report downloadable streams")

    ranked: list[tuple[int, int, int, int, str, str]] = []
    for stream_id, info in streams.items():
        height = stream_height(stream_id, info)
        if height > max_height:
            continue
        quality = str(info.get("quality", ""))
        codec_rank = 3 if "avc" in quality.lower() else 2 if "hevc" in quality.lower() else 1
        video_only_rank = 1 if info.get("has_audio") is False else 0
        known_height = 1 if height else 0
        ranked.append((known_height, height, video_only_rank, codec_rank, str(stream_id), quality))

    if not ranked:
        raise RuntimeError(f"no stream at or below {max_height}p is available")
    known, height, _, _, stream_id, quality = max(ranked)
    if not known:
        height = 0
    return StreamChoice(stream_id=stream_id, height=height, quality=quality)


# A page description is mostly sponsor copy and boilerplate, so mining is
# deliberately stingy: a wrong hotword is worse than a missing one.
MAX_DESCRIPTION_TERMS = 15
MAX_CONTEXT_CHARS = 600
# Azure Speech rejects a phraseList keyword longer than this.
MAX_KEYWORD_CHARS = 50
_NOISE = re.compile(r"https?://\S+|www\.\S+|[@#]\w+", re.I)
# Chapter lists are timestamp-led lines; their prose is navigation, not vocabulary.
_CHAPTER_LINE = re.compile(r"^\s*\d{1,3}:\d{2}(?::\d{2})?\b.*$", re.M)
# Capitalised runs of one to four words, and CJK runs of two to six characters.
# Spaces and tabs only. \s+ spanned newlines and glued a name to whatever
# started the next line, producing hotwords like "Tokamak LE\n\nSubscribe".
_PROPER = re.compile(r"\b[A-Z][\w.+#-]*(?:[ \t]+[A-Z][\w.+#-]*){0,3}\b")
# Common nouns that lead a sentence and are useless as hotwords on their own.
_STOP = {
    "the", "this", "that", "a", "an", "and", "but", "for", "with", "casters",
    "caster", "players", "player", "subscribe", "follow", "watch", "video",
    "intro", "outro", "game", "games", "part", "episode", "new", "my", "our",
    "in", "on", "at", "it", "we", "you", "they", "he", "she", "if", "so",
}
_CJK_RUN = re.compile(r"[\u3400-\u9fff]{2,6}")


# A description is usually a paragraph or two of substance followed by socials,
# sponsor copy and legal text. Everything from the first such marker is dropped.
_BOILERPLATE = re.compile(
    r"^.*\b(discord|twitch|patreon|instagram|twitter|tiktok|facebook|merch|"
    r"sponsor|subscribe|follow me|my socials|business enquir|copyright|"
    r"all rights reserved|kijkwijzer)\b.*$",
    re.I | re.M,
)
# Platform, scheduling and legal words that are never worth an ASR hotword.
_BOILERPLATE_TERMS = {
    "discord", "twitch", "patreon", "instagram", "twitter", "tiktok", "facebook",
    "youtube", "merch", "support", "tech", "live", "cet", "cest", "pst", "est",
    "utc", "gmt", "dutch", "english", "kijkwijzer", "copyright", "music",
    "outro", "intro", "thumbnail", "edited", "channel", "stream", "streaming",
}


def _before_boilerplate(description: str) -> str:
    """Drop the lines that are socials, sponsor copy or legal text.

    Cutting the whole description at the first such line threw away 60 percent
    of a real page, including the caster's name, because the socials block sat
    near the top. Filtering line by line keeps the substance wherever it sits.
    """
    kept = [line for line in description.splitlines() if not _BOILERPLATE.match(line)]
    return "\n".join(kept)


def description_terms(description: str, *, already: Sequence[str] = ()) -> list[str]:
    """Names and terms worth adding as ASR hotwords, from a page description."""
    if not description:
        return []
    cleaned = _CHAPTER_LINE.sub(" ", _NOISE.sub(" ", _before_boilerplate(description)))
    seen = {a.lower() for a in already}
    out: list[str] = []
    for match in list(_PROPER.finditer(cleaned)) + list(_CJK_RUN.finditer(cleaned)):
        term = match.group(0).strip().strip(".,;:!?-")
        words = term.split()
        # Drop a leading common noun such as "Casters Lowko" -> "Lowko".
        while len(words) > 1 and words[0].lower() in _STOP:
            words.pop(0)
        term = " ".join(words)
        if len(term) < 2 or term.lower() in seen:
            continue
        if len(words) == 1 and (term.lower() in _STOP or term.lower() in _BOILERPLATE_TERMS):
            continue
        if all(w.lower() in _BOILERPLATE_TERMS for w in words):
            continue
        seen.add(term.lower())
        out.append(term)
        if len(out) >= MAX_DESCRIPTION_TERMS:
            break
    return out


def infer_context(title: str, description: str = "") -> str:
    """ASR hotwords from the title, optionally enriched from the page description.

    With no description the output is byte-identical to what it always was, so
    existing jobs are unaffected.
    """
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_.+#-]{2,}|[\u3400-\u9fff]{2,}", title)
    unique = list(dict.fromkeys(tokens))[:20]
    # Mined names join the vocabulary list rather than trailing after it. The
    # MAI hotword extractor reads only up to the first full stop after the
    # marker, so anything appended past it never reaches the recogniser.
    terms = unique + [t for t in description_terms(description, already=unique)]
    # No term may contain a full stop. The hotword extractor reads only as far
    # as the first one after the marker, so a token like "WAR." silently
    # truncated the list to whatever preceded it.
    terms = [t.strip(".,;:") for t in terms]
    # Azure rejects any keyword over 50 characters with a 400 that fails the job.
    terms = [t for t in terms if t and "." not in t and len(t) <= MAX_KEYWORD_CHARS]
    terms = list(dict.fromkeys(terms))[:20]
    vocabulary = ", ".join(terms) if terms else title
    # "Vocabulary:" is a marker _phrases_from_context recognises. The previous
    # wording said "Likely names," with a comma, matched nothing, and made the
    # extractor split the whole sentence into over-long fragments.
    context = f'The video title is "{title}". Vocabulary: {vocabulary}.'
    return context[:MAX_CONTEXT_CHARS]


# Ask for only the fields we use, after merging. Dumping the entire info dict
# would include signed CDN URLs, request headers and every available format.
_DOWNLOAD_FIELDS = ("after_move:%(.{filepath,id,title,extractor_key,webpage_url,format_id,"
                    "format,description,uploader,upload_date,vcodec})j")


def download_url(url: str, job_dir: Path, *, audio_only: bool, max_height: int,
                 cookies: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """Extract and download in one yt-dlp invocation, including muxed fallback."""
    job_dir.mkdir(parents=True, exist_ok=True)
    if cookies is None:
        return _download(url, job_dir, audio_only, max_height, None)
    # yt-dlp saves its cookie jar on exit. Leave the supplied file untouched.
    with tempfile.TemporaryDirectory(dir=job_dir) as scratch:
        jar = Path(scratch) / "cookies.txt"
        shutil.copyfile(cookies, jar)
        return _download(url, job_dir, audio_only, max_height, jar)


def _download(url: str, job_dir: Path, audio_only: bool, max_height: int,
              cookies: Path | None) -> tuple[Path, dict[str, Any]]:
    # Direct file links can lack height metadata. Check the result with ffprobe.
    video = f"bestvideo[height<=?{max_height}]+bestaudio/best[height<=?{max_height}]"
    audio = "bestaudio[audio_channels<=2]/bestaudio"
    selector = f"{audio}/{video}" if audio_only else video
    if not audio_only and not is_bilibili_video_url(url) and not re.match(
        r"https?://(?:[\w-]+\.)*(?:youtube\.com|youtu\.be)/", url, re.IGNORECASE
    ):
        # A podcast or direct audio link has no picture to select.
        selector = f"{video}/bestaudio"
    command = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
        "--playlist-items", "1", "--no-progress", "--no-simulate", "--js-runtimes", "node",
        "--merge-output-format", "mkv", "--print", _DOWNLOAD_FIELDS,
        "-P", str(job_dir.resolve()), "-o", "media.%(ext)s", "-f", selector,
    ]
    if cookies:
        command.extend(["--cookies", str(cookies)])
    result = subprocess.run([*command, "--", url], text=True, capture_output=True)
    if result.returncode:
        detail = result.stderr.strip()[-1000:] or f"exit status {result.returncode}"
        if is_bilibili_video_url(url) and "unable to extract initial state" in detail.lower():
            if bilibili_en_fallback_enabled():
                return _retry_empty_bilibili_page(url, job_dir, max_height, cookies)
            detail += " Try `vstudio configure --bilibili-en-fallback on` for an empty page."
        raise RuntimeError(f"yt-dlp: {detail}")
    try:
        info = json.loads(result.stdout)
        path = Path(info["filepath"])
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("yt-dlp did not report a single downloaded file") from exc
    if (path.resolve().parent != job_dir.resolve() or not re.fullmatch(r"media\.[A-Za-z0-9]+", path.name)
            or path.suffix in {".part", ".ytdl"} or path.is_symlink()
            or not path.is_file() or not path.stat().st_size):
        raise RuntimeError("yt-dlp did not save a nonempty file in the job's media directory")
    # rename_job rewrites the original path prefix, including symlinked roots.
    return job_dir / path.name, info


def _retry_empty_bilibili_page(url: str, job_dir: Path, max_height: int,
                               cookies: Path | None) -> tuple[Path, dict[str, Any]]:
    """The opt-in /en/ page reader uses you-get. Never retry a CDN error here."""
    options = ["--cookies", str(cookies)] if cookies else []
    try:
        metadata = json.loads(run(you_get_command("--json", *options, url), capture=True).stdout)
        choice = choose_stream(metadata, max_height=max_height)
        run(you_get_command("--force", "--no-caption", "--format", choice.stream_id,
                            "--output-dir", str(job_dir), "--output-filename", "video",
                            *options, url), capture=True)
    except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        detail = (getattr(exc, "stderr", "") or getattr(exc, "stdout", "") or "")[-500:]
        raise RuntimeError(f"yt-dlp found no initial state; Bilibili /en/ retry failed: {detail}") from exc
    files = [p for p in job_dir.glob("video.*")
             if p.suffix.lower() in VIDEO_EXTENSIONS and p.is_file() and p.stat().st_size]
    if len(files) != 1:
        raise RuntimeError("Bilibili /en/ retry did not produce one video")
    return files[0], {
        "title": metadata.get("title"), "extractor_key": "BiliBili",
        "webpage_url": metadata.get("url") or url, "format_id": choice.stream_id,
        "format": choice.quality,
    }


def extract_chunks(video: Path, temp_dir: Path, chunk_seconds: int = 45) -> list[Path]:
    chunks_dir = temp_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    pattern = chunks_dir / "chunk-%05d.wav"
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-f",
            "segment",
            "-segment_time",
            str(chunk_seconds),
            "-reset_timestamps",
            "1",
            str(pattern),
        ]
    )
    chunks = sorted(chunks_dir.glob("chunk-*.wav"))
    if not chunks:
        raise RuntimeError("ffmpeg produced no audio chunks")
    return chunks


def media_duration(path: Path) -> float:
    result = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture=True,
    )
    return float(result.stdout.strip())


def format_timestamp(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def take_frame(manifest_path: Path, timestamp: str) -> Path:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    frames = manifest.setdefault("screenshots", [])
    if len(frames) >= 10:
        raise RuntimeError("the 10-screenshot limit has been reached for this video")
    if manifest.get("audio_only"):
        raise RuntimeError("this job fetched the audio only, so there is no picture to grab. "
                           "Create the job again without --audio-only to get the video.")
    video = Path(manifest["media"])
    if not video.exists():
        raise RuntimeError("video has already been deleted")
    frames_dir = manifest_path.parent / "frames"
    frames_dir.mkdir(exist_ok=True)
    safe_timestamp = re.sub(r"[^0-9A-Za-z]+", "-", timestamp).strip("-") or "frame"
    output = frames_dir / f"{len(frames) + 1:02d}-{safe_timestamp}.jpg"
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            timestamp,
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output),
        ]
    )
    frames.append({"timestamp": timestamp, "path": str(output)})
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output


def cleanup(manifest_path: Path, *, keep_video: bool = False) -> list[Path]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    removed: list[Path] = []
    video = Path(manifest["media"])
    # A local source is referenced where the user keeps it. Deleting it would
    # destroy their own recording, so only downloaded media is ever removed.
    borrowed = manifest.get("source_kind") == "local"
    if video.exists() and not keep_video and not borrowed:
        video.unlink()
        removed.append(video)
    for name in ("temp", "asr/work"):
        scratch = manifest_path.parent / name
        if scratch.exists():
            shutil.rmtree(scratch)
            removed.append(scratch)
    frames_dir = manifest_path.parent / "frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
        removed.append(frames_dir)
    if frames_dir in removed or not frames_dir.exists():
        # The frame files are gone, so the paths pointing at them are dangling.
        # Keep the count for the record and drop the broken references.
        screenshots = manifest.get("screenshots") or []
        if screenshots:
            manifest["screenshots_taken"] = len(screenshots)
        manifest["screenshots"] = []
    manifest["temporary_media_cleaned"] = True
    manifest["media_retained"] = video.exists()
    if borrowed:
        manifest["source_preserved"] = True
    manifest["cleaned"] = not video.exists()
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return removed


def media_resolution(path: Path) -> tuple[int, int] | None:
    """Return (width, height) of the first video stream, or None if there is none."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    match = re.match(r"^\s*(\d+)x(\d+)", result.stdout or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def asr_weights_present(model_id: str) -> Path | None:
    """Return the cached snapshot directory for a HuggingFace repo, if any.

    Honours HF_HUB_CACHE and HF_HOME the same way huggingface_hub does, so the
    pre-flight check does not quietly look in the wrong place for anyone who
    moved their cache.
    """
    override = os.environ.get("HF_HUB_CACHE")
    if override:
        roots = [Path(override)]
    elif os.environ.get("HF_HOME"):
        roots = [Path(os.environ["HF_HOME"]) / "hub"]
    else:
        roots = [Path.home() / ".cache" / "huggingface" / "hub"]
    folder = "models--" + model_id.replace("/", "--")
    for root in roots:
        candidate = root / folder
        if candidate.is_dir() and any(candidate.rglob("*.safetensors")):
            return candidate
    return None


def synth_probe_clip(target: Path, seconds: float = 1.0) -> Path:
    """Write a short tone used only to prove an ASR endpoint answers."""
    run([
        "ffmpeg",
        "-v", "error", "-y", "-f", "lavfi",
        "-i", f"sine=frequency=440:duration={seconds}",
        "-ar", "16000", "-ac", "1", str(target),
    ])
    return target


def is_local_source(value: str) -> bool:
    """True when the argument names a file on disk rather than a URL."""
    if "://" in value:
        return False
    return Path(value).expanduser().is_file()


def probe_media(path: Path) -> dict[str, Any]:
    """Stream inventory for any container ffmpeg can read.

    No extension allowlist: ffmpeg decides what it can decode, so mp4, mkv,
    webm, mov, avi, ts, mp3, m4a, flac, opus and wav all arrive here the same
    way. Only the absence of audio makes a file unusable.
    """
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "stream=codec_type,width,height:stream_disposition=attached_pic",
            "-show_entries", "format=duration",
            "-of", "json", str(path),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe cannot read {path}: {result.stderr.strip()[:200]}")
    payload = json.loads(result.stdout or "{}")
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    duration = payload.get("format", {}).get("duration")
    return {
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "has_video": video is not None,
        "width": int(video["width"]) if video and video.get("width") else None,
        "height": int(video["height"]) if video and video.get("height") else None,
        "duration": round(float(duration), 3) if duration else None,
    }


# A track marked with any of these is not the programme audio: it is narration
# for the visually impaired, a director's commentary, or a karaoke mix. Picking
# one transcribes the wrong thing and nothing downstream would notice.
_UNUSABLE_DISPOSITIONS = ("comment", "visual_impaired", "descriptions", "karaoke")


def audio_streams(path: Path) -> list[dict[str, Any]]:
    """Every audio track in the file, with what is known about each."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_streams",
         "-of", "json", str(path)],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe cannot read the audio tracks of {path}")
    streams = []
    for order, stream in enumerate(json.loads(result.stdout or "{}").get("streams") or []):
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        streams.append({
            "track": order,                       # index among audio streams, for -map 0:a:N
            "stream_index": int(stream.get("index", order)),
            "codec": stream.get("codec_name") or "",
            "channels": int(stream.get("channels") or 0),
            "language": str(tags.get("language") or "").lower(),
            "title": str(tags.get("title") or ""),
            "default": bool(disposition.get("default")),
            "flags": sorted(k for k, v in disposition.items() if v and k in _UNUSABLE_DISPOSITIONS),
        })
    return streams


# Containers tag a track with ISO 639-2 while a locale like ja-JP carries
# ISO 639-1, and the two do not share a prefix: "jpn" does not start with "ja".
# Matching on one or the other silently picked the wrong track.
_LANGUAGE_ALIASES = {
    "en": {"en", "eng"}, "zh": {"zh", "zho", "chi", "cmn", "yue"},
    "ja": {"ja", "jpn"}, "ko": {"ko", "kor"}, "fr": {"fr", "fra", "fre"},
    "de": {"de", "deu", "ger"}, "es": {"es", "spa"}, "it": {"it", "ita"},
    "ru": {"ru", "rus"}, "pt": {"pt", "por"}, "nl": {"nl", "nld", "dut"},
    "ar": {"ar", "ara"}, "hi": {"hi", "hin"}, "tr": {"tr", "tur"},
    "pl": {"pl", "pol"}, "sv": {"sv", "swe"}, "id": {"id", "ind"},
    "vi": {"vi", "vie"}, "th": {"th", "tha"}, "uk": {"uk", "ukr"},
}


def language_forms(value: str) -> set[str]:
    """Every code that names the same language as `value`, or just it."""
    code = str(value or "").replace("_", "-").split("-")[0].strip().lower()
    if not code:
        return set()
    for forms in _LANGUAGE_ALIASES.values():
        if code in forms:
            return forms
    return {code}


def choose_audio_stream(
    streams: Sequence[Mapping[str, Any]], *, language: str | None = None
) -> dict[str, Any]:
    """Pick the track to transcribe and say why.

    A file with one track needs no thought. With several the order is: drop the
    tracks that are not the programme, prefer one whose language was asked for,
    then the one the container marks default, then the first. The reason is
    reported so an orchestrator can question the choice when a file carries two
    plausible languages.
    """
    if not streams:
        raise RuntimeError("the file has no audio stream, so there is nothing to transcribe")
    if len(streams) == 1:
        return {**streams[0], "reason": "the only audio track"}

    usable = [s for s in streams if not s["flags"]] or list(streams)
    wanted = language_forms(language or "")
    if wanted:
        name = sorted(wanted)[0]
        matching = [s for s in usable if s["language"] in wanted]
        if matching:
            best = min(matching, key=lambda s: (not s["default"], s["track"]))
            return {**best, "reason": f"the only {name} track" if len(matching) == 1
                    else f"the default {name} track"}
    marked = [s for s in usable if s["default"]]
    if len(marked) == 1:
        return {**marked[0], "reason": "the track the file marks as default"}
    best = min(usable, key=lambda s: (not s["default"], s["track"]))
    return {**best, "reason": "the first usable track, with nothing to prefer another by"}


def title_from_filename(path: Path) -> str:
    """A readable title from a filename, for job naming and ASR hotwords."""
    stem = re.sub(r"[._]+", " ", path.stem)
    stem = re.sub(r"\s{2,}", " ", stem).strip()
    return stem or path.name

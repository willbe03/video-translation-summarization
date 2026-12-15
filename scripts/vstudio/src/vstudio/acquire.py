"""Turn whatever the user gave us into a media file plus what we know about it.

A URL is downloaded into the job directory. A local file is referenced where it
sits, because these are routinely gigabytes and copying one wastes minutes and
disk. Nothing else in the pipeline needs to know which it was.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from vstudio.media import (
    audio_streams,
    canonical_url,
    choose_audio_stream,
    download_url,
    infer_context,
    is_local_source,
    probe_media,
    title_from_filename,
)


def describe_source(source: str) -> dict[str, Any]:
    """Classify the argument before any work starts, so a typo fails fast."""
    if is_local_source(source):
        path = Path(source).expanduser().resolve()
        return {"kind": "local", "path": str(path), "title": title_from_filename(path)}
    if "://" in source:
        return {"kind": "url", "url": source, "title": ""}
    raise RuntimeError(
        f"{source!r} is neither a readable file nor a URL. Check the path, or pass "
        f"a link beginning with https://."
    )


def _audio_choice(media: Path, language: str | None) -> dict[str, Any]:
    streams = audio_streams(media)
    chosen = choose_audio_stream(streams, language=language)
    return {
        "audio_track": chosen["track"],
        "audio_track_reason": chosen["reason"],
        "audio_tracks": streams,
        "audio_track_ambiguous": len(streams) > 1,
    }


def _citation_url(source: str, info: dict[str, Any]) -> str:
    """Link to the selected part, without share parameters or an old seek time."""
    site = str(info.get("extractor_key") or "").lower()
    video_id = str(info.get("id") or "")
    if site == "bilibili":
        match = re.fullmatch(r"(BV[a-zA-Z0-9]+)(?:_p(\d+))?", video_id)
        if match:
            part = f"?p={match[2]}" if match[2] else ""
            return f"https://www.bilibili.com/video/{match[1]}/{part}"
    if site == "youtube" and re.fullmatch(r"[\w-]+", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    return canonical_url(info.get("webpage_url") or source)


def acquire(
    source: str,
    job: Path,
    *,
    cookies: Path | None = None,
    max_height: int = 720,
    language: str | None = None,
    audio_only: bool = False,
) -> dict[str, Any]:
    described = describe_source(source)
    if described["kind"] == "local":
        media = Path(described["path"])
        probe = probe_media(media)
        if not probe["has_audio"]:
            raise RuntimeError(f"{media} has no audio stream, so there is nothing to transcribe.")
        title = described["title"]
        return {
            "source": source,
            "source_kind": "local",
            "media": str(media),
            "media_borrowed": True,
            "title": title,
            "duration": probe["duration"],
            "has_video": probe["has_video"],
            "width": probe["width"],
            "height": probe["height"],
            "page": {},
            "asr_context": infer_context(title),
            **_audio_choice(media, language),
        }

    media, info = download_url(canonical_url(source), job / "media", cookies=cookies,
                               max_height=max_height, audio_only=audio_only)
    title = str(info.get("title") or media.stem)
    page = {
        "description": str(info.get("description") or "")[:2000],
        "uploader": str(info.get("uploader") or ""),
        "published": str(info.get("upload_date") or ""),
    }
    probe = probe_media(media)
    if not probe["has_audio"] or not probe["duration"]:
        raise RuntimeError("downloaded media has no usable audio or duration")
    if probe["has_video"]:
        if info.get("vcodec") == "none" or (probe["height"] or 0) > max_height:
            raise RuntimeError("downloaded video does not match the selected format")
    elif not audio_only and info.get("vcodec") != "none":
        raise RuntimeError("downloaded media has no picture; expected a video")
    return {
        "source": source,
        "source_kind": "url",
        "url": _citation_url(source, info),
        "site": info.get("extractor_key") or "",
        "video_id": info.get("id") or "",
        "media": str(media),
        "media_borrowed": False,
        "title": title,
        "stream": {"id": info.get("format_id"), "height": probe["height"] or 0,
                   "quality": info.get("format") or ""},
        "audio_only": not probe["has_video"],
        "duration": probe["duration"],
        "has_video": probe["has_video"],
        "width": probe["width"],
        "height": probe["height"],
        "page": page,
        "asr_context": infer_context(title, str(page.get("description") or "")),
        **_audio_choice(media, language),
    }

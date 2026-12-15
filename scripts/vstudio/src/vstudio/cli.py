"""Command line for the deterministic half of the pipeline.

Every command takes a job directory, does one thing, and prints JSON on stdout
so the calling agent can act on the result without reading an artifact. Errors
print one sentence saying what to do next and exit 1, because an agent reading
a traceback learns nothing it can act on.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from vstudio import agents, asr, glossary, jobs, pipeline, pool, post, review, tasks
from vstudio.acquire import acquire, describe_source
from vstudio.cues import join_words
from vstudio.media import cleanup, media_resolution, resolve_ass_ffmpeg, run, take_frame
from vstudio.summary import check_summary
from vstudio.timestamps import iter_timestamps, linkify_summary
from vstudio.verify import verify_translation

MAI_MODEL_ENV = "VSTUDIO_MAI_MODEL"  # vstudio.asr.mai.MODEL_ENV, without importing the backend


def apply_stage(job: Path, stage: str, work) -> dict[str, Any]:
    """Run an apply step, recording the worker round and the checking separately."""
    dispatch = tasks.dispatch_timing(job, stage)
    with jobs.timed(job, f"apply-{stage}") as extra:
        result = work()
        extra.update({k: v for k, v in result.items() if not isinstance(v, (list, dict))})
    if dispatch is not None:
        seconds = dispatch.pop("seconds")
        jobs.record_timing(job, f"dispatch-{stage}", seconds, **dispatch)
    return result


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def job_arg(value: str) -> Path:
    return Path(value).expanduser().resolve()


# --- commands ---


def cmd_configure(args: argparse.Namespace) -> int:
    values: dict[str, str] = {}
    if args.artifacts:
        root = Path(args.artifacts).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        values[jobs.ARTIFACTS_ENV] = str(root)
    if args.provider:
        values[jobs.PROVIDER_ENV] = args.provider
    if args.concurrency:
        values[pipeline.CONCURRENCY_ENV] = str(args.concurrency)
    if args.bilibili_en_fallback:
        values[jobs.BILIBILI_EN_FALLBACK_ENV] = "1" if args.bilibili_en_fallback == "on" else "0"
    if args.mai_model:
        values[MAI_MODEL_ENV] = args.mai_model
    if args.worker_command:
        pool.command(args.worker_command, Path("brief.md"), model="m", effort="e")
        values[pool.COMMAND_ENV] = args.worker_command
    if args.worker_command and jobs._unquote(jobs._quote(args.worker_command)) != args.worker_command:
        raise RuntimeError("the worker command cannot be stored as written; drop the outer quotes")
    for setting in args.tier or []:
        name, _, spec = setting.partition("=")
        name = name.strip().lower()
        if name not in agents.TIER_DEFAULTS:
            raise RuntimeError(
                f"unknown tier {name!r}; known: {', '.join(sorted(agents.TIER_DEFAULTS))}"
            )
        model, effort = agents.parse_tier(spec)
        values[agents.tier_env_name(name)] = f"{model}/{effort}"
    if args.postprocess:
        values[post.POSTPROCESS_ENV] = args.postprocess
    post.check_milliseconds(snap_gap_ms=args.snap_gap_ms, lead_ms=args.lead_ms, lag_ms=args.lag_ms)
    for env, value in ((post.SNAP_GAP_ENV, args.snap_gap_ms), (post.LEAD_ENV, args.lead_ms),
                       (post.LAG_ENV, args.lag_ms)):
        if value is not None:
            values[env] = str(value)
    path = jobs.write_config(values)
    emit({"config": str(path), "settings": jobs.load_config()})
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {
        "config": str(jobs.config_path()),
        "settings": jobs.load_config(),
        "artifacts_root": str(jobs.artifacts_root()),
        "skill_dir": str(_skill_dir()),
        # Resolved, not the defaults, so a configured tier is visible here
        # rather than only in whatever the agent files happen to say.
        "tiers": {
            name: f"{model}/{effort}"
            for name in sorted(agents.TIER_DEFAULTS)
            for model, effort in [agents.tier(name)]
        },
        "providers": {},
    }
    for package in ("yt-dlp", "yt-dlp-ejs"):
        try:
            report[package.replace("-", "_")] = version(package)
        except PackageNotFoundError:
            report[package.replace("-", "_")] = None
    for name in ("ffmpeg", "ffprobe", "node", "deno"):
        found = subprocess.run(["which", name], capture_output=True, text=True).stdout.strip()
        report[name] = found or None
    try:
        report["ffmpeg_with_ass"] = resolve_ass_ffmpeg()
    except RuntimeError as exc:
        report["ffmpeg_with_ass"] = None
        report["ffmpeg_with_ass_error"] = str(exc)
    for name in asr.backend_names():
        entry: dict[str, Any] = {}
        try:
            backend = asr.load_backend(name)
            entry["requirements"] = backend.capabilities.requirements
            backend.preflight()
            entry["ready"] = True
            describe = getattr(backend, "report", None)
            if describe is not None:
                entry.update(describe(live=args.live))
        except RuntimeError as exc:
            entry["ready"] = False
            entry["reason"] = str(exc)
        report["providers"][name] = entry
    report["artifacts_root_writable"] = os.access(
        jobs.artifacts_root().parent if not jobs.artifacts_root().exists() else jobs.artifacts_root(),
        os.W_OK,
    )
    emit(report)
    return 0


def cmd_worker_prompt(args: argparse.Namespace) -> int:
    """The instructions every worker gets, for a harness with no definition file
    and for the fallback when a definition has not loaded yet."""
    print(agents.SYSTEM_PROMPT)
    return 0


def cmd_install_agents(args: argparse.Namespace) -> int:
    skill_dir = Path(args.skill_dir).expanduser().resolve() if args.skill_dir else _skill_dir()
    dest = Path(args.dest).expanduser() if args.dest else agents.default_destination(args.harness)
    if args.remove:
        emit({"harness": args.harness, "destination": str(dest),
              "removed": [str(p) for p in agents.remove(dest, harness=args.harness)]})
        return 0
    written = agents.install(dest, harness=args.harness, skill_dir=skill_dir)
    emit({
        "harness": args.harness,
        "destination": str(dest),
        "written": [str(p) for p in written],
        "note": (
            "hermes needs no files; delegate_task carries the prompt inline"
            if args.harness == "hermes"
            else "Claude Code reads this directory at startup, so these take effect "
                 "in the next session. Until then workers fall back to the generic "
                 "subagent with `vstudio worker-prompt`."
            if args.harness == "claude" else None
        ),
    })
    return 0


def _skill_dir() -> Path:
    """The skill root: .../<skill>/scripts/vstudio/src/vstudio/cli.py."""
    return Path(__file__).resolve().parents[4]


def cmd_new(args: argparse.Namespace) -> int:
    described = describe_source(args.source)
    root = Path(args.job_root).expanduser() if args.job_root else None
    job = jobs.new_job_dir(args.title or described.get("title") or "video", root=root)
    jobs.write_manifest(job, {"job": str(job), "source": args.source, "stage": "acquiring"})
    with jobs.timed(job, "acquire", source_kind=described["kind"]):
        facts = acquire(args.source, job, cookies=Path(args.cookies) if args.cookies else None,
                        max_height=args.max_height, language=args.language,
                        audio_only=getattr(args, "audio_only", False))
    manifest = jobs.read_manifest(job)
    manifest.update(facts)
    manifest["stage"] = "acquired"
    if args.title:
        manifest["title"] = args.title
    jobs.write_manifest(job, manifest)
    job = jobs.rename_job(job, manifest["title"])
    manifest = jobs.read_manifest(job)
    report = {"job": str(job), "title": manifest["title"], "duration": manifest.get("duration"),
              "media": manifest["media"], "source_kind": manifest["source_kind"],
              "has_video": manifest.get("has_video"),
              "audio_only": manifest.get("audio_only", False),
              "audio_track": manifest.get("audio_track"),
              "audio_track_reason": manifest.get("audio_track_reason"),
              "page_description": bool((manifest.get("page") or {}).get("description"))}
    if manifest.get("audio_track_ambiguous"):
        # More than one track means a choice was made. Show what was on offer so
        # the orchestrator can override before an hour of ASR runs on a dub.
        report["audio_tracks"] = [
            {k: v for k, v in stream.items() if k in
             ("track", "language", "title", "channels", "default", "flags")}
            for stream in manifest.get("audio_tracks") or []
        ]
        report["override_with"] = f"vstudio asr {job} --audio-track N"
    emit(report)
    return 0


def cmd_asr(args: argparse.Namespace) -> int:
    if args.mai_model:
        os.environ[MAI_MODEL_ENV] = args.mai_model
    job = args.job
    manifest = jobs.read_manifest(job)
    provider = args.provider or os.environ.get("VSTUDIO_ASR_PROVIDER") or "mai"
    track = args.audio_track if args.audio_track is not None else int(manifest.get("audio_track") or 0)
    context = args.context if args.context is not None else str(manifest.get("asr_context") or "")
    with jobs.timed(job, "asr", provider=provider) as extra:
        payload = asr.transcribe(
            Path(manifest["media"]),
            job / "asr",
            provider=provider,
            title=str(manifest.get("title") or job.name),
            context=context,
            language=args.language,
            concurrency=args.concurrency,
            split_seconds=args.split_seconds,
            whole_file=args.whole_file,
            refresh=args.refresh,
            track=track,
        )
        extra["words"] = payload["word_count"]
        extra.update(uploaded_bytes=payload["uploaded_bytes"], cache_hits=payload["cache_hits"])
    model = None
    if provider == "mai":
        from vstudio.asr.mai import model_name

        model = model_name()
    jobs.update_manifest(
        job,
        stage="transcribed",
        asr_provider=provider,
        audio_track=track,
        source_language=payload["language"] or manifest.get("source_language") or "",
        word_count=payload["word_count"],
        asr_model=model or provider,
    )
    emit({"job": str(job), "provider": provider, **({"model": model} if model else {}),
          "words": payload["word_count"],
          "language": payload["language"], "audio_track": track,
          "windows": len(payload["windows"]), "cache_hits": payload["cache_hits"],
          "uploaded_format": payload["uploaded_format"], "uploaded_bytes": payload["uploaded_bytes"],
          "timings": payload["timings"], "transcript": str(job / "asr" / "transcript.md")})
    return 0


def _page_text(manifest: dict[str, Any]) -> str:
    page = manifest.get("page") or {}
    return " ".join(str(page.get(k) or "") for k in ("uploader", "description")).strip()


def cmd_plan_segment(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    language = args.language or manifest.get("source_language") or "English"
    emit(pipeline.plan_segment(args.job, language=language, size=args.size,
                               concurrency=args.concurrency))
    return 0


def cmd_apply_segment(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "segment", lambda: pipeline.apply_segment(args.job))
    jobs.update_manifest(args.job, stage="segmented", cue_count=result["cues"])
    emit(result)
    return 0


def cmd_plan_translate(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    jobs.update_manifest(
        args.job,
        source_language=args.source_language or manifest.get("source_language") or "English",
        target_language=args.target_language,
        style=args.style or manifest.get("style") or "",
    )
    manifest = jobs.read_manifest(args.job)
    emit(pipeline.plan_translate(
        args.job,
        source_language=manifest["source_language"],
        target_language=manifest["target_language"],
        instructions=manifest.get("style") or "",
        page_text="" if args.no_page_text else _page_text(manifest),
        size=args.size,
        concurrency=args.concurrency,
    ))
    return 0


def cmd_apply_translate(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "translate", lambda: pipeline.apply_translate(args.job))
    jobs.update_manifest(args.job, stage="translated")
    emit(result)
    return 0


def cmd_plan_proofread(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    emit(pipeline.plan_proofread(
        args.job,
        source_language=manifest.get("source_language") or "English",
        target_language=manifest.get("target_language") or "",
        instructions=manifest.get("style") or "",
        page_text="" if args.no_page_text else _page_text(manifest),
        size=args.size,
        only=args.only,
        concurrency=args.concurrency,
    ))
    return 0


def cmd_apply_proofread(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "proofread", lambda: pipeline.apply_proofread(args.job))
    jobs.update_manifest(args.job, stage="proofread")
    emit(result)
    return 0


def cmd_plan_glossary(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    jobs.update_manifest(
        args.job,
        source_language=args.source_language or manifest.get("source_language") or "English",
        target_language=args.target_language,
        style=args.style or manifest.get("style") or "",
    )
    manifest = jobs.read_manifest(args.job)
    emit(pipeline.plan_glossary(
        args.job,
        source_language=manifest["source_language"],
        target_language=manifest["target_language"],
        instructions=manifest.get("style") or "",
        page_text="" if args.no_page_text else _page_text(manifest),
    ))
    return 0


def cmd_apply_glossary(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "glossary", lambda: pipeline.apply_glossary(args.job))
    jobs.update_manifest(args.job, glossary_entries=result["entries"])
    emit(result)
    return 0


def cmd_plan_cohere(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    emit(pipeline.plan_cohere(
        args.job,
        source_language=manifest.get("source_language") or "English",
        target_language=manifest.get("target_language") or "",
        instructions=manifest.get("style") or "",
    ))
    return 0


def cmd_apply_cohere(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "cohere", lambda: pipeline.apply_cohere(args.job))
    jobs.update_manifest(args.job, stage="cohered")
    emit(result)
    return 0


def cmd_glossary_report(args: argparse.Namespace) -> int:
    job = args.job
    path = job / "cues" / "glossary.json"
    if not path.is_file():
        raise RuntimeError(f"{job} has no applied glossary. Run plan-glossary and apply-glossary first.")
    entries = json.loads(path.read_text(encoding="utf-8"))
    words = json.loads((job / "asr" / "words.json").read_text(encoding="utf-8"))["words"]
    stages = {}
    for name in ("translated", "proofread", "final"):
        cues_path = job / "cues" / f"{name}.json"
        if cues_path.is_file():
            stages[name] = json.loads(cues_path.read_text(encoding="utf-8"))
    measured = glossary.report(entries, join_words(words), stages)
    if "proofread" in stages and "final" in stages:
        measured["coherence"] = glossary.coherence_changes(entries, stages["proofread"], stages["final"])
    emit(measured)
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    subtitle_format = args.format or manifest.get("subtitle_format") or "srt"
    with jobs.timed(args.job, "render"):
        output = pipeline.render(args.job, subtitle_format=subtitle_format, font=args.font)
    result: dict[str, Any] = {"subtitles": str(output), "subtitle_format": subtitle_format}
    if args.burn:
        result["video"] = _burn(args.job, manifest, output, subtitle_format, args.font)
        result["video_delivered_sha256"] = None
    jobs.update_manifest(args.job, stage="rendered", **result)
    emit(result)
    return 0


def _burn(job: Path, manifest: dict[str, Any], output: Path, subtitle_format: str,
          font: str | None, cues: Any = None) -> str:
    if manifest.get("audio_only"):
        raise RuntimeError("this job was created with --audio-only, so there is no video to "
                           "burn subtitles into. Create it again without --audio-only.")
    media = Path(manifest["media"])
    burned = job / "out" / f"{job.name}-subtitled.mp4"
    styled = output if subtitle_format == "ass" else pipeline.render(
        job, subtitle_format="ass", font=font, output=job / "cues" / "burn.ass", cues=cues)
    with jobs.timed(job, "burn"):
        size = media_resolution(media)
        if not size:
            raise RuntimeError(f"{media} has no video stream to burn subtitles into")
        run([resolve_ass_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(media), "-vf", f"ass={_filter_path(styled)}",
             "-c:a", "copy", str(burned)])
    return str(burned)


def cmd_plan_postcheck(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    emit(post.plan_postcheck(
        args.job,
        source_language=manifest.get("source_language") or "English",
        target_language=manifest.get("target_language") or "",
        size=args.size,
        concurrency=args.concurrency,
    ))
    return 0


def cmd_apply_postcheck(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "postcheck", lambda: post.apply_postcheck(args.job))
    jobs.update_manifest(args.job, stage="postchecked")
    emit(result)
    return 0


def cmd_postprocess(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    subtitle_format = args.format or manifest.get("subtitle_format") or "srt"
    settings = post.postprocess_settings(
        enabled=True if args.on else False if args.off else None, snap_gap_ms=args.snap_gap_ms,
        lead_ms=args.lead_ms, lag_ms=args.lag_ms)
    with jobs.timed(args.job, "postprocess"):
        result, delivered = post.postprocess(args.job, settings=settings,
                                             subtitle_format=subtitle_format, font=args.font)
    if args.burn:
        result["video"] = _burn(args.job, manifest, Path(result["subtitles"]), subtitle_format,
                                args.font, cues=delivered)
    delivered_sha = post.delivered_fingerprint(args.job)
    if "video" in result:
        video = {"video": result["video"], "video_delivered_sha256": delivered_sha}
    elif manifest.get("video_delivered_sha256") != delivered_sha:
        video = {"video": None, "video_delivered_sha256": None}
        stale = Path(manifest["video"]) if manifest.get("video") else None
        if stale and stale.parent == args.job / "out" and stale.is_file():
            stale.unlink()
            result["removed_stale_video"] = str(stale)
    else:
        video = {}
    jobs.update_manifest(args.job, stage="postprocessed", subtitles=result["subtitles"],
                         subtitle_format=subtitle_format, **video)
    result["refreshed"] = post.refresh_other_formats(args.job, Path(result["subtitles"]), subtitle_format,
                                                     delivered, font=args.font)
    emit(result)
    return 0


def _filter_path(path: Path) -> str:
    """Escape a path for use inside an ffmpeg filter argument.

    A colon separates filter options and a backslash escapes, so a job whose
    directory holds either would silently build the wrong filter graph.
    """
    return str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def cmd_verify(args: argparse.Namespace) -> int:
    job = args.job
    manifest = jobs.read_manifest(job)
    final_path = job / "cues" / "final.json"
    if not final_path.is_file():
        final_path = job / "cues" / "translated.json"
    final = json.loads(final_path.read_text(encoding="utf-8"))
    draft_path = job / "cues" / "translated.json"
    draft = json.loads(draft_path.read_text(encoding="utf-8")) if draft_path.is_file() else None
    subs = manifest.get("subtitles")
    count = subtitle_format = times = None
    if subs and Path(subs).is_file():
        text = Path(subs).read_text(encoding="utf-8-sig")
        if Path(subs).suffix == ".srt":
            subtitle_format = "srt"
            blocks = [block.splitlines() for block in text.replace("\r\n", "\n").split("\n\n") if block.strip()]
            count = len(blocks)
            times = [tuple(part.strip() for part in block[1].split("-->", 1))
                     for block in blocks if len(block) > 1 and "-->" in block[1]]
        else:
            events = [line[len("Dialogue:"):].split(",", 3) for line in text.splitlines()
                      if line.startswith("Dialogue:")]
            count = len(events)
            times = [(event[1].strip(), event[2].strip()) for event in events if len(event) > 2]
            subtitle_format = "ass" if "[V4+ Styles]" in text else "unknown"
    words_path = job / "asr" / "words.json"
    words = (json.loads(words_path.read_text(encoding="utf-8"))["words"]
             if words_path.is_file() else None)
    glossary_path = job / "cues" / "glossary.json"
    entries = (json.loads(glossary_path.read_text(encoding="utf-8"))
               if glossary_path.is_file() else None)
    report = verify_translation(manifest, final, draft, words,
                                subtitle_count=count, subtitle_format=subtitle_format,
                                subtitle_times=times,
                                glossary_entries=entries)
    emit(report)
    return 0 if report["ok"] else 1


def cmd_plan_summarize(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    language = (args.language or manifest.get("summary_language")
                or manifest.get("source_language") or "English")
    jobs.update_manifest(args.job, summary_language=language)
    emit(pipeline.plan_summarize(
        args.job,
        language=language,
        instructions=args.style or "",
        seconds=args.seconds,
        concurrency=args.concurrency,
    ))
    return 0


def cmd_apply_summarize(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "summarize", lambda: pipeline.apply_summarize(
        args.job, allow_gaps=getattr(args, "allow_gaps", False)))
    emit(result)
    return 0


def cmd_check_task(args: argparse.Namespace) -> int:
    """Check one worker's result as soon as it ends, so only that brief goes back."""
    path = Path(args.task).expanduser().resolve()
    directory = path.parent if path.is_file() else path
    if not (directory / tasks.BRIEF).is_file():
        raise RuntimeError(f"{args.task} is not a task: pass a brief.md path or its directory")
    stage = directory.parent.name
    check = pool.TASK_CHECKS.get(stage)
    if check is None:
        raise RuntimeError(f"check-task covers {', '.join(pool.TASK_CHECKS)} tasks; "
                           f"{directory} is a {stage} task, so run apply-{stage} after the round")
    started = args.started
    try:
        checked = check(directory)
    except RuntimeError as exc:  # no result written
        tasks.record_attempt(directory, ok=False, started=started, problem=str(exc)[:300])
        raise
    problems = pool.problems(checked)
    attempt = tasks.record_attempt(directory, ok=not problems, started=started,
                                   normalized=checked["normalized"], problem="; ".join(problems))
    emit({"task": str(directory), "stage": stage, "attempt": attempt, "ok": not problems,
          "citations_normalized": checked["normalized"], "problems": problems})
    return 0 if not problems else 1


def cmd_run_workers(args: argparse.Namespace) -> int:
    result = pool.run_stage(
        args.job, args.stage, template=args.command,
        concurrency=args.concurrency or pipeline._concurrency(None), retries=args.retries,
        timeout=args.timeout, only=args.only.split(",") if args.only else None, rerun=args.rerun,
        stall_factor=args.stall_factor, stall_floor=args.stall_floor,
    )
    emit(result)
    return 0 if result["ok"] else 1


def cmd_plan_synthesize(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    emit(pipeline.plan_synthesize(
        args.job,
        language=(args.language or manifest.get("summary_language")
                  or manifest.get("source_language") or "English"),
        instructions=args.style or "",
    ))
    return 0


def cmd_apply_synthesize(args: argparse.Namespace) -> int:
    dispatch = tasks.dispatch_timing(args.job, "synthesize")
    with jobs.timed(args.job, "apply-synthesize"):
        output = pipeline.apply_synthesize(args.job)
    if dispatch is not None:
        jobs.record_timing(args.job, "dispatch-synthesize", dispatch.pop("seconds"), **dispatch)
    stray = pipeline.citations_not_in_notes(args.job, output.read_text(encoding="utf-8"))
    linked, problems = _link_summary(args.job, output)
    jobs.update_manifest(args.job, stage="summarized", summary=str(output))
    emit({"summary": str(output), "sections": len(review.load_sections(args.job)),
          "timestamps_linked": linked, "citation_problems": problems,
          "citations_not_in_notes": stray})
    return 0


def _link_summary(job: Path, output: Path) -> tuple[int, list[str]]:
    """Turn the summary's citations into links that seek the player, in place."""
    manifest = jobs.read_manifest(job)
    text = output.read_text(encoding="utf-8")
    url, site = str(manifest.get("url") or ""), str(manifest.get("site") or "")
    if not url:
        return 0, []
    text, problems = linkify_summary(text, url=url, site=site, duration=manifest.get("duration"))
    output.write_text(text, encoding="utf-8")
    # Every citation the pass could turn into a link. Counting the ones left
    # unlinked instead reports zero, because after the pass those are exactly
    # the problems.
    return len(iter_timestamps(text, include_linked=True)) - len(problems), problems


def cmd_plan_review(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    emit(review.plan_review(
        args.job,
        language=(args.language or manifest.get("summary_language")
                  or manifest.get("source_language") or "English"),
        instructions=args.style or "",
        concurrency=args.concurrency,
    ))
    return 0


def cmd_apply_review(args: argparse.Namespace) -> int:
    result = apply_stage(args.job, "review", lambda: review.apply_review(args.job))
    linked, problems = _link_summary(args.job, Path(result["summary"]))
    emit({**result, "timestamps_linked": linked, "citation_problems": problems})
    return 0


def cmd_check_summary(args: argparse.Namespace) -> int:
    job = args.job
    manifest = jobs.read_manifest(job)
    asr_payload = json.loads((job / "asr" / "words.json").read_text(encoding="utf-8"))
    # The gap check compares where speech stops to how long the video runs, so
    # it has to read the words. A whole-file provider reports one window that
    # spans the video whether or not it transcribed any of it.
    transcript = [{"start": w["start"], "end": w["end"]} for w in asr_payload["words"]]
    summary_path = job / "out" / "summary.md"
    report = check_summary(
        manifest,
        transcript,
        summary_path.read_text(encoding="utf-8") if summary_path.is_file() else None,
    )
    emit(report)
    return 0 if report["ok"] else 1


def cmd_frame(args: argparse.Namespace) -> int:
    emit({"frame": str(take_frame(jobs.manifest_path(args.job), args.at))})
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    removed = cleanup(jobs.manifest_path(args.job), keep_video=args.keep_video)
    emit({"removed": [str(p) for p in removed]})
    return 0


def cmd_timing(args: argparse.Namespace) -> int:
    print(jobs.timing_report(args.job))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    manifest = jobs.read_manifest(args.job)
    present = {
        name: (args.job / rel).is_file()
        for name, rel in (
            ("transcript", "asr/transcript.md"),
            ("cues", "cues/cues.json"),
            ("translated", "cues/translated.json"),
            ("final", "cues/final.json"),
            ("checked", "cues/checked.json"),
            ("delivered", "cues/delivered.json"),
            ("summary", "out/summary.md"),
        )
    }
    current = post.built_from_current_final(args.job)
    present["checked"] = present["checked"] and current
    present["delivered"] = present["delivered"] and current
    emit({"job": str(args.job), "stage": manifest.get("stage"), "title": manifest.get("title"),
          "duration": manifest.get("duration"), "artifacts": present})
    return 0


# --- parser ---


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vstudio", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def job_command(name: str, handler, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("job", type=job_arg)
        p.set_defaults(handler=handler)
        return p

    def plan_command(name: str, handler, help_text: str,
                     size_help: str = "rows per worker, overriding the spread") -> argparse.ArgumentParser:
        p = job_command(name, handler, help_text)
        p.add_argument(
            "--concurrency", type=int,
            help=f"how many workers this harness runs at once; defaults to "
                 f"${pipeline.CONCURRENCY_ENV}. The work is spread evenly across "
                 f"that many, within the batch sizes each stage can work well at.",
        )
        p.add_argument("--size", type=int, help=size_help)
        return p

    p = sub.add_parser("doctor", help="report what is installed and which ASR providers are ready")
    p.add_argument("--live", action="store_true",
                   help="also send a one second clip to each cloud provider to prove the key works")
    p.set_defaults(handler=cmd_doctor)

    p = sub.add_parser("configure", help="record the artifacts directory and default ASR provider")
    p.add_argument("--artifacts", help="directory jobs are created in")
    p.add_argument("--provider", choices=asr.backend_names(), help="default ASR provider")
    p.add_argument("--concurrency", type=int,
                   help="how many workers this harness runs at once, for example 10 on Hermes")
    p.add_argument("--bilibili-en-fallback", choices=["on", "off"],
                   help="retry a Bilibili video page that comes back without its data through "
                        "/en/video/, for machines outside mainland China (default off)")
    p.add_argument("--tier", action="append", metavar="NAME=MODEL/EFFORT",
                   help="what a worker tier means, for example deep=opus/high. Repeatable. "
                        f"Tiers: {', '.join(sorted(agents.TIER_DEFAULTS))}")
    p.add_argument("--mai-model", choices=["MAI-Transcribe-2", "MAI-Transcribe-2.5"],
                   help="which MAI model transcribes; MAI-Transcribe-2.5 unless set")
    p.add_argument("--worker-command", metavar="TEMPLATE",
                   help="how this harness starts one worker, for run-workers; see your harness "
                        "file. Placeholders: {brief} {task} {model} {effort} {worker_prompt}")
    p.add_argument("--postprocess", choices=["on", "off"],
                   help="whether postprocess snaps and pads the delivered timing; on by default")
    p.add_argument("--snap-gap-ms", type=int,
                   help=f"join neighbours closer than this; default {post.DEFAULT_SNAP_GAP_MS}")
    p.add_argument("--lead-ms", type=int,
                   help=f"show each group this early; default {post.DEFAULT_LEAD_MS}")
    p.add_argument("--lag-ms", type=int,
                   help=f"keep each group up this long after; default {post.DEFAULT_LAG_MS}")
    p.set_defaults(handler=cmd_configure)

    p = sub.add_parser("install-agents", help="write the worker definitions for a harness")
    p.add_argument("--harness", required=True, choices=["claude", "codex", "hermes"])
    p.add_argument("--dest", help="defaults to the harness's own agent directory")
    p.add_argument("--skill-dir", help="defaults to the skill this package ships in")
    p.add_argument("--remove", action="store_true", help="delete the definitions install wrote")
    p.set_defaults(handler=cmd_install_agents)

    p = sub.add_parser("worker-prompt",
                       help="print the instructions a worker needs when no definition is loaded")
    p.set_defaults(handler=cmd_worker_prompt)

    p = sub.add_parser("new", help="create a job from a URL or a local file")
    p.add_argument("source")
    p.add_argument("--job-root", help=f"defaults to ${jobs.ARTIFACTS_ENV} or ./runs")
    p.add_argument("--title")
    p.add_argument("--cookies")
    p.add_argument("--max-height", type=int, default=720)
    p.add_argument("--language", help="expected spoken language, which picks the audio "
                                      "track on a file that carries several")
    p.add_argument("--audio-only", action="store_true",
                   help="speech-only jobs from a URL: fetch just the audio track, falling "
                        "back to the full video when the site has no separate audio. Leaves "
                        "no picture for burn-in or `frame`")
    p.set_defaults(handler=cmd_new)

    p = job_command("asr", cmd_asr, "transcribe the job's media")
    p.add_argument("--provider", choices=asr.backend_names())
    p.add_argument("--language", help="BCP-47 locale such as en-US; omit to auto-detect")
    p.add_argument("--context", help="ASR hotwords; omit to use the ones mined at acquire time")
    p.add_argument("--concurrency", type=int,
                   help="requests at once; defaults to what the provider tolerates (MAI: 6)")
    p.add_argument("--audio-track", type=int,
                   help="which audio track to transcribe, overriding the one chosen at acquire")
    size = p.add_mutually_exclusive_group()
    size.add_argument("--split-seconds", type=int,
                      help="MAI window length in seconds, at least 30 (default 600)")
    size.add_argument("--whole-file", action="store_true",
                      help="send MAI one request, which is slower and must stay under two hours")
    p.add_argument("--refresh", action="store_true",
                   help="ignore MAI results saved by an earlier run of this job")
    p.add_argument("--mai-model", choices=["MAI-Transcribe-2", "MAI-Transcribe-2.5"],
                   help="which MAI model to use for this run, overriding the setting")

    p = plan_command("plan-segment", cmd_plan_segment, "write cue-splitting tasks")
    p.add_argument("--language")
    job_command("apply-segment", cmd_apply_segment, "build cues from the segment results")

    p = plan_command("plan-translate", cmd_plan_translate, "write translation tasks")
    p.add_argument("--target-language", required=True)
    p.add_argument("--source-language")
    p.add_argument("--style", help="tone, localization and terminology instructions")
    p.add_argument("--no-page-text", action="store_true")
    job_command("apply-translate", cmd_apply_translate, "merge the translation results")

    p = plan_command("plan-proofread", cmd_plan_proofread, "write proofreading tasks")
    p.add_argument("--only", type=int, nargs="*", help="cue ids to revisit instead of all")
    p.add_argument("--no-page-text", action="store_true")
    job_command("apply-proofread", cmd_apply_proofread, "merge the proofreading results")

    p = job_command("plan-glossary", cmd_plan_glossary,
                    "write the task that decides names and terms from the whole transcript")
    p.add_argument("--target-language", required=True)
    p.add_argument("--source-language")
    p.add_argument("--style", help="tone, localization and terminology instructions")
    p.add_argument("--no-page-text", action="store_true")
    job_command("apply-glossary", cmd_apply_glossary, "check and store the glossary")

    job_command("plan-cohere", cmd_plan_cohere,
                "write the task that makes the whole subtitle set consistent")
    job_command("apply-cohere", cmd_apply_cohere, "apply the coherence corrections")
    job_command("glossary-report", cmd_glossary_report,
                "measure the glossary and how each stage follows it")

    p = job_command("render", cmd_render, "write the bilingual subtitle file")
    p.add_argument("--format", choices=pipeline.SUBTITLE_FORMATS,
                   help="srt or ass; defaults to the job's last render, else srt")
    p.add_argument("--font", help="replace the template's 思源黑体 CN in ass output and burned video")
    p.add_argument("--burn", action="store_true", help="also burn the subtitles into the video")

    job_command("verify", cmd_verify, "check the finished translation mechanically")

    plan_command("plan-postcheck", cmd_plan_postcheck,
                 "after verify: write tasks that resolve overlapping lines",
                 size_help="overlapping stretches per worker, overriding the spread")
    job_command("apply-postcheck", cmd_apply_postcheck, "check and apply the overlap fixes")
    p = job_command("postprocess", cmd_postprocess,
                    "after post-check: snap and pad the timing and write the delivered file")
    p.add_argument("--format", choices=pipeline.SUBTITLE_FORMATS,
                   help="srt or ass; defaults to the job's last render")
    p.add_argument("--font", help="replace the template's 思源黑体 CN in ass output and burned video")
    p.add_argument("--burn", action="store_true", help="also burn the delivered subtitles into the video")
    switch = p.add_mutually_exclusive_group()
    switch.add_argument("--on", action="store_true", help=f"snap and pad even when ${post.POSTPROCESS_ENV} is off")
    switch.add_argument("--off", action="store_true", help="deliver the post-checked timing unchanged")
    p.add_argument("--snap-gap-ms", type=int, help=f"overrides ${post.SNAP_GAP_ENV}")
    p.add_argument("--lead-ms", type=int, help=f"overrides ${post.LEAD_ENV}")
    p.add_argument("--lag-ms", type=int, help=f"overrides ${post.LAG_ENV}")

    p = plan_command("plan-summarize", cmd_plan_summarize, "write per-part summary tasks")
    p.add_argument("--language")
    p.add_argument("--style")
    p.add_argument("--seconds", type=int, default=pipeline.SUMMARY_SECONDS_PER_TASK)
    p = job_command("apply-summarize", cmd_apply_summarize, "collect the per-part notes")
    p.add_argument("--allow-gaps", action="store_true",
                   help="report uncited stretches instead of refusing them; only after a "
                        "re-dispatch left the same ad or off-topic stretch uncited")

    p = job_command("run-workers", cmd_run_workers,
                    "run a stage's workers through the harness command, keeping every slot busy")
    p.add_argument("stage", choices=sorted(tasks.STAGES))
    p.add_argument("--command", help=f"worker command template; defaults to ${pool.COMMAND_ENV}")
    p.add_argument("--concurrency", type=int,
                   help=f"workers at once; defaults to ${pipeline.CONCURRENCY_ENV}, else "
                        f"{pool.DEFAULT_LIMIT}")
    p.add_argument("--retries", type=int, default=1,
                   help="extra attempts for a part that is refused or writes nothing (default 1)")
    p.add_argument("--timeout", type=float, default=pool.DEFAULT_TIMEOUT,
                   help=f"seconds before one worker is stopped (default {pool.DEFAULT_TIMEOUT})")
    p.add_argument("--only", help="comma-separated task names, such as 003,007")
    p.add_argument("--rerun", action="store_true",
                   help="run every task again, including those that already pass")
    p.add_argument("--stall-factor", type=float, default=pool.STALL_FACTOR,
                   help="on the light and standard tiers, restart once a worker this many times "
                        "slower than the median of this run's finished ones; 0 turns it off")
    p.add_argument("--stall-floor", type=float, default=pool.STALL_FLOOR,
                   help=f"never restart a worker before this many seconds "
                        f"(default {pool.STALL_FLOOR:g})")

    p = sub.add_parser("check-task", help="check one worker's result as soon as it ends")
    p.add_argument("task", help="the task's brief.md or its directory")
    p.add_argument("--started", type=float,
                   help="epoch seconds when this attempt was launched, for timing")
    p.set_defaults(handler=cmd_check_task)

    p = job_command("plan-synthesize", cmd_plan_synthesize, "write the assembly task")
    p.add_argument("--language")
    p.add_argument("--style")
    job_command("apply-synthesize", cmd_apply_synthesize, "write summary.md and link its timestamps")
    job_command("check-summary", cmd_check_summary, "check that the summary covers the video")
    p = job_command("plan-review", cmd_plan_review,
                    "write review tasks over the summary's sections, in stretches of the video")
    p.add_argument("--language")
    p.add_argument("--style", help="the user's instructions for the summary, so reviewers hold it to them")
    p.add_argument("--concurrency", type=int,
                   help=f"most reviewers for the body; defaults to {review.MAX_REVIEW_TASKS}")
    job_command("apply-review", cmd_apply_review, "apply the reviewers' edits to the summary")

    p = job_command("frame", cmd_frame, "grab a still for a visual question")
    p.add_argument("--at", required=True, help="timestamp such as 00:12:30")

    p = job_command("cleanup", cmd_cleanup, "delete downloaded media and scratch files")
    p.add_argument("--keep-video", action="store_true")

    job_command("timing", cmd_timing, "print how long each step took")
    job_command("status", cmd_status, "print the job's stage and artifacts")
    return parser


def main(argv: list[str] | None = None) -> int:
    jobs.load_config()
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except RuntimeError as exc:
        print(f"vstudio: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"vstudio: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

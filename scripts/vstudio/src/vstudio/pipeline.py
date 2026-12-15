"""The stages an agent drives: plan work, then apply what the workers returned.

Nothing here calls a model. `plan_*` slices an artifact into task directories;
`apply_*` reads the answers, checks them against what was asked, and writes the
next artifact. Anything a check can catch is caught here rather than left for a
model to notice.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from vstudio import glossary, prompts, tasks
from vstudio.media import media_resolution
from vstudio.timestamps import FORBIDDEN_HINT, canonicalize_citations, forbidden_citations, iter_timestamps
from vstudio.cues import (
    HANGING_SECONDS,
    apply_translations,
    internal_silence,
    boundary_readability_issues,
    boundaries_from_lines,
    build_cues,
    join_words,
    lexical_weight,
    render_bilingual_ass,
    render_bilingual_srt,
    repair_boundaries,
    split_at_silences,
    strip_punctuation,
    validate_boundaries,
)

# One wording for every refusal, matching prompts.CITATION_FORMAT.
_ALLOWED_FORM = ("Only one time in half-width parentheses with ASCII digits is allowed, such "
                 "as (01:38): no range, no list in one bracket, no words or spaces inside, no "
                 "other brackets, no hours, no full-width brackets, colon or digits.")

# Every stage has a range its batch may sit in. Below the floor a worker has
# lost the surrounding speech it needs to judge a break or keep a term
# consistent. Above the ceiling it is writing enough in one answer that a
# truncation costs more than another round would have. The preferred size is
# what to use when nothing is known about how many workers can run at once.
@dataclass(frozen=True)
class Batching:
    floor: int
    preferred: int
    ceiling: int


# A floor of 150 words is about a minute of speech, enough to see whole
# sentences either side of a break. Twenty cues is roughly the same span, which
# is what carries a pronoun chain and a repeated term through a translation.
SEGMENT_BATCH = Batching(floor=150, preferred=400, ceiling=1200)
TRANSLATE_BATCH = Batching(floor=20, preferred=40, ceiling=150)
PROOFREAD_BATCH = Batching(floor=20, preferred=60, ceiling=200)

CONCURRENCY_ENV = "VSTUDIO_CONCURRENCY"


def batch_size(total: int, batching: Batching, concurrency: int | None) -> int:
    """Spread the work across every worker the harness will run at once.

    This is not a cap. Given how many workers can run together, the batch is
    whatever divides the work evenly among them, so a short video uses fewer,
    larger batches and a long one uses more. The two bounds are quality
    limits rather than scheduling ones: an even split that would fall below the
    floor is widened, which leaves slots idle on purpose because a worker
    without context segments worse, and one that would pass the ceiling is
    narrowed, which spills into a second wave.
    """
    if not concurrency or concurrency < 1:
        return batching.preferred
    even = -(-total // concurrency)
    return max(batching.floor, min(batching.ceiling, even))


def _concurrency(explicit: int | None) -> int | None:
    if explicit is not None:
        return explicit
    configured = os.environ.get(CONCURRENCY_ENV)
    try:
        return int(configured) if configured else None
    except ValueError:
        return None


def _wave_plan(count: int, concurrency: int | None) -> dict[str, Any]:
    """Tell the orchestrator whether one round of dispatch will do."""
    if not concurrency or count <= concurrency:
        return {"tasks_planned": count, "waves": 1}
    return {
        "tasks_planned": count,
        "waves": -(-count // concurrency),
        "dispatch_at_once": concurrency,
        "note": (
            f"this harness runs {concurrency} workers at a time, so keep at most "
            f"{concurrency} running. Start the next brief as soon as one finishes if your "
            f"harness file shows how; otherwise dispatch in groups of {concurrency} and wait "
            f"for each group. Run apply once, after the last brief."
        ),
    }
# Neighbours shown around a proofreading batch so a fix at a seam can see what
# it has to agree with.
PROOFREAD_CONTEXT_CUES = 4
# Six minutes is about a dozen thirty-second rows. At fifteen minutes a part
# held thirty rows and the note taker on the cheap route dropped a third of
# them, leaving a six minute hole the synthesis could not see.
SUMMARY_SECONDS_PER_TASK = 360
# A run of uncited transcript rows longer than this inside one part means the
# note taker skipped a stretch rather than condensing it.
SUMMARY_MAX_UNCITED_SECONDS = 120.0


def _read(job: Path, *parts: str) -> Any:
    path = job.joinpath(*parts)
    if not path.is_file():
        raise RuntimeError(f"{path} does not exist yet. Run the stage that writes it first.")
    return json.loads(path.read_text(encoding="utf-8"))


def _write(job: Path, value: Any, *parts: str) -> Path:
    path = job.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


_TERMINAL = (".", "?", "!", "。", "？", "！")


def batch_words(words: Sequence[Mapping[str, Any]], size: int) -> list[tuple[int, int]]:
    """Contiguous word ranges of about `size`, ending at a sentence where possible.

    Size is measured with `lexical_weight`, so a recogniser that returns
    Japanese a character at a time still gets batches of about `size` words.
    """
    weights = [lexical_weight(str(word.get("text", ""))) for word in words]
    ranges: list[tuple[int, int]] = []
    start = 0
    total = len(words)
    while start < total:
        end, filled = start, weights[start]
        while end + 1 < total and filled + weights[end + 1] <= size:
            end += 1
            filled += weights[end]
        if end < total - 1:
            # Walk back looking for a sentence end, but never shorten a batch by
            # more than a quarter: landing mid-clause costs less than halving
            # the context a worker gets to read.
            floor = max(start, end - max(1, (end - start + 1) // 4))
            for index in range(end, floor - 1, -1):
                if str(words[index].get("text", "")).rstrip().endswith(_TERMINAL):
                    end = index
                    break
        ranges.append((start, end))
        start = end + 1
    return ranges


def batch_items(items: Sequence[Any], size: int) -> list[list[Any]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


# --- segment ---

# Inside a phrase a recogniser leaves gaps of a tenth of a second or two, and a
# pause a listener notices starts around a third of a second. The threshold is
# the video's own 90th percentile gap, which adapts to fast and slow speakers,
# held above that floor and below the hanging threshold so that every silence
# long enough to leave a subtitle on screen is marked.
PAUSE_FLOOR_SECONDS = 0.3
PAUSE_CEILING_SECONDS = HANGING_SECONDS


def pause_threshold(words: Sequence[Mapping[str, Any]]) -> float:
    gaps = sorted(float(b["start"]) - float(a["end"]) for a, b in zip(words, words[1:])
                  if float(b["start"]) > float(a["end"]))
    if not gaps:
        return PAUSE_CEILING_SECONDS
    return min(PAUSE_CEILING_SECONDS, max(PAUSE_FLOOR_SECONDS, gaps[int(len(gaps) * 0.9)]))


def _text_with_pauses(words: Sequence[Mapping[str, Any]], threshold: float) -> tuple[str, int]:
    """The words as plain text, with a line break wherever the speaker paused."""
    lines: list[str] = []
    current: list[Mapping[str, Any]] = []
    reached = 0.0
    for word in words:
        if current and float(word["start"]) - reached >= threshold:
            lines.append(join_words(current))
            current = []
        reached = max(reached, float(word["end"])) if current else float(word["end"])
        current.append(word)
    if current:
        lines.append(join_words(current))
    return "\n".join(lines), max(0, len(lines) - 1)


def plan_segment(
    job: Path,
    *,
    language: str,
    size: int | None = None,
    concurrency: int | None = None,
) -> dict[str, Any]:
    asr = _read(job, "asr", "words.json")
    words = asr["words"]
    tasks.reset_stage(job, "segment")
    limit = _concurrency(concurrency)
    glossary_running = _glossary_running(job)
    if glossary_running and limit and limit > 1:
        # The glossary worker is dispatched alongside this stage and takes a slot.
        limit -= 1
    weight = math.ceil(sum(lexical_weight(str(word["text"])) for word in words))
    size = size or batch_size(weight, SEGMENT_BATCH, limit)
    ranges = batch_words(words, size)
    instructions = prompts.segment(language=language)
    directories = []
    characters = breaks = 0
    threshold = pause_threshold(words)
    for index, (start, end) in enumerate(ranges):
        payload, pauses = _text_with_pauses(words[start : end + 1], threshold)
        characters += len(payload)
        breaks += pauses
        directories.append(
            tasks.write_task(
                job, "segment", index, len(ranges),
                instructions=instructions,
                payload=payload,
                meta={"first_word": start, "last_word": end},
            )
        )
    return tasks.plan(job, "segment", directories, words=len(words),
                      words_per_task=size, glossary_slot=glossary_running,
                      payload_characters=characters,
                      pause_threshold_seconds=round(threshold, 2), pause_breaks=breaks,
                      **_wave_plan(len(ranges), limit))


def apply_segment(job: Path) -> dict[str, Any]:
    asr = _read(job, "asr", "words.json")
    words = asr["words"]
    boundaries: list[dict[str, Any]] = []
    repairs: list[str] = []
    for directory in tasks.task_dirs(job, "segment"):
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        offset = int(meta["first_word"])
        count = int(meta["last_word"]) - offset + 1
        lines = tasks.read_lines_result(directory)
        local, notes = boundaries_from_lines(lines, words[offset : offset + count])
        if not local:
            raise RuntimeError(f"{directory} proposed no cue boundaries. Re-dispatch it.")
        repaired, repair_notes = repair_boundaries(
            local, count, max_words=prompts.MAX_WORDS_PER_CUE,
            weights=[lexical_weight(str(w["text"])) for w in words[offset : offset + count]],
        )
        local, silence_notes = split_at_silences(repaired, words[offset : offset + count])
        repairs.extend(f"{directory.name}: {note}" for note in notes + repair_notes + silence_notes)
        validate_boundaries(local, count)
        for item in local:
            boundaries.append(
                {
                    "start_word": int(item["start_word"]) + offset,
                    "end_word": int(item["end_word"]) + offset,
                    "text": str(item.get("text") or ""),
                }
            )
    validate_boundaries(boundaries, len(words))
    cues = build_cues(words, boundaries)
    _write(job, cues, "cues", "cues.json")
    issues = boundary_readability_issues(words, boundaries)
    _write(job, issues, "cues", "readability.json")
    hanging = [c["id"] for c in cues
               if internal_silence(words[c["start_word"] : c["end_word"] + 1]) >= HANGING_SECONDS]
    return {"cues": len(cues), "readability_warnings": len(issues),
            "hanging_cues": len(hanging), "hanging_cue_ids": hanging[:20],
            "boundary_repairs": repairs}


# --- translate ---


def plan_translate(
    job: Path,
    *,
    source_language: str,
    target_language: str,
    instructions: str = "",
    page_text: str = "",
    size: int | None = None,
    concurrency: int | None = None,
) -> dict[str, Any]:
    cues = _read(job, "cues", "cues.json")
    entries = _glossary(job)
    tasks.reset_stage(job, "translate")
    limit = _concurrency(concurrency)
    size = size or batch_size(len(cues), TRANSLATE_BATCH, limit)
    body = prompts.translate(
        source_language=source_language,
        target_language=target_language,
        instructions=instructions,
        page_text=page_text,
        glossary=glossary.brief_block(entries),
    )
    batches = batch_items(cues, size)
    directories = [
        tasks.write_task(
            job, "translate", index, len(batches),
            instructions=body,
            payload=[
                {
                    "id": int(c["id"]),
                    "start": round(float(c["start"]), 2),
                    "end": round(float(c["end"]), 2),
                    "source": c["source"],
                }
                for c in batch
            ],
        )
        for index, batch in enumerate(batches)
    ]
    return tasks.plan(job, "translate", directories, cues=len(cues),
                      cues_per_task=size, glossary_entries=len(entries),
                      **_wave_plan(len(batches), limit))


def apply_translate(job: Path) -> dict[str, Any]:
    cues = _read(job, "cues", "cues.json")
    translations: dict[int, str] = {}
    uncertainties: list[dict[str, Any]] = []
    for directory in tasks.task_dirs(job, "translate"):
        rows, questions, junk = parse_id_lines(tasks.read_lines_result(directory))
        if junk:
            raise RuntimeError(
                f"{directory} wrote {len(junk)} line(s) that do not start with a cue id, "
                f"the first being {junk[0][:60]!r}. Re-dispatch it."
            )
        translations.update(rows)
        uncertainties.extend(questions)
    absent = tasks.missing((int(c["id"]) for c in cues), translations)
    if absent:
        raise RuntimeError(
            f"{len(absent)} cues came back untranslated, ids {absent[:20]}"
            f"{' ...' if len(absent) > 20 else ''}. Re-dispatch the task whose payload holds them."
        )
    translated = apply_translations(cues, translations)
    _write(job, translated, "cues", "translated.json")
    _write(job, [{**u, "stage": "translate"} for u in uncertainties], "cues", "uncertainties.json")
    return {"cues": len(translated), "uncertainties": len(uncertainties)}


def parse_id_lines(
    lines: Sequence[str],
) -> tuple[dict[int, str], list[dict[str, Any]], list[str]]:
    """Split `<id><tab><text>` lines from `? <id> <question>` lines and junk.

    Whitespace rather than a literal tab, because a worker asked for a tab
    sometimes writes spaces and the id is unambiguous either way.
    """
    rows: dict[int, str] = {}
    questions: list[dict[str, Any]] = []
    junk: list[str] = []
    for line in lines:
        if line.startswith("?"):
            parts = line[1:].strip().split(None, 1)
            if parts and parts[0].rstrip(":.").isdigit():
                questions.append({"id": int(parts[0].rstrip(":.")),
                                  "question": parts[1].strip() if len(parts) > 1 else ""})
            else:
                questions.append({"id": None, "question": line[1:].strip()})
            continue
        head, _, tail = line.partition("\t")
        if not tail:
            head, _, tail = line.partition(" ")
        head = head.strip().rstrip(":.")
        if not head.isdigit() or not tail.strip():
            junk.append(line)
            continue
        rows[int(head)] = tail.strip()
    return rows, questions, junk


def _normalize_uncertainties(value: Any) -> list[dict[str, Any]]:
    """Accept the shape the prompt asked for and the bare strings models also send."""
    out: list[dict[str, Any]] = []
    for item in value or []:
        if isinstance(item, dict):
            out.append({"id": item.get("id"), "question": str(item.get("question") or item)})
        elif str(item).strip():
            out.append({"id": None, "question": str(item).strip()})
    return out


# --- proofread ---


def plan_proofread(
    job: Path,
    *,
    source_language: str,
    target_language: str,
    instructions: str = "",
    page_text: str = "",
    size: int | None = None,
    only: Sequence[int] | None = None,
    concurrency: int | None = None,
) -> dict[str, Any]:
    cues = _read(job, "cues", "translated.json")
    by_id = {int(c["id"]): c for c in cues}
    selected = [c for c in cues if only is None or int(c["id"]) in set(only)]
    if not selected:
        raise RuntimeError("no cues selected for proofreading")
    # A targeted rerun sits beside the full pass rather than replacing it, and
    # apply lets the later task win for every cue it covers.
    root = tasks.stage_root(job, "proofread")
    if only is None or not root.is_dir():
        tasks.reset_stage(job, "proofread")
    offset = len(tasks.task_dirs(job, "proofread")) if root.is_dir() else 0
    limit = _concurrency(concurrency)
    size = size or batch_size(len(selected), PROOFREAD_BATCH, limit)
    body = prompts.proofread(
        source_language=source_language,
        target_language=target_language,
        instructions=instructions,
        page_text=page_text,
        glossary=glossary.brief_block(_glossary(job)),
    )
    order = [int(c["id"]) for c in cues]
    position = {cue_id: index for index, cue_id in enumerate(order)}
    batches = batch_items(selected, size)
    directories = []
    for index, batch in enumerate(batches):
        ids = [int(c["id"]) for c in batch]
        first, last = position[ids[0]], position[ids[-1]]
        before = order[max(0, first - PROOFREAD_CONTEXT_CUES) : first]
        after = order[last + 1 : last + 1 + PROOFREAD_CONTEXT_CUES]
        payload = [_proof_row(by_id[i], context=True) for i in before]
        payload += [_proof_row(c) for c in batch]
        payload += [_proof_row(by_id[i], context=True) for i in after]
        directories.append(
            tasks.write_task(
                job, "proofread", offset + index, offset + len(batches),
                instructions=body,
                payload=payload,
                meta={"ids": ids},
            )
        )
    return tasks.plan(job, "proofread", directories, cues=len(selected),
                      cues_per_task=size, **_wave_plan(len(batches), limit))


def _proof_row(cue: Mapping[str, Any], *, context: bool = False) -> dict[str, Any]:
    row = {"id": int(cue["id"]), "source": cue["source"], "draft": cue["translation"]}
    if context:
        row["context"] = True
    return row


def apply_proofread(job: Path) -> dict[str, Any]:
    cues = _read(job, "cues", "translated.json")
    translated = {int(c["id"]): dict(c) for c in cues}
    by_id = {int(c["id"]): dict(c) for c in cues}
    unchecked: list[str] = []
    uncertainties: list[dict[str, Any]] = []
    for directory in tasks.task_dirs(job, "proofread"):
        result = tasks.read_result(directory)
        assigned = set(json.loads((directory / "meta.json").read_text(encoding="utf-8"))["ids"])
        uncertainties = [u for u in uncertainties if u["id"] not in assigned]
        if isinstance(result, dict):
            uncertainties.extend(_normalize_uncertainties(result.get("uncertainties")))
            checked = result.get("checked")
            if not isinstance(checked, int) or checked < len(assigned):
                unchecked.append(f"{directory.name} reported checked={checked} of {len(assigned)}")
        # Tasks apply in the order they were planned, so a targeted rerun starts
        # its cues over from the translation instead of stacking on the full pass.
        for cue_id in assigned:
            by_id[cue_id] = dict(translated[cue_id])
        for row in tasks.rows(result, "cues"):
            cue_id = int(row["id"])
            if cue_id not in assigned:
                raise RuntimeError(
                    f"{directory} returned cue {cue_id}, which was context only. "
                    f"A context row must never be edited."
                )
            target = by_id[cue_id]
            for key, field in (("source", "source"), ("translation", "translation")):
                value = str(row.get(key) or "").strip()
                if value and strip_punctuation(value) != target[field]:
                    target[field] = strip_punctuation(value)
    changed = sum(by_id[i][field] != translated[i][field]
                  for i in by_id for field in ("source", "translation"))
    final = [by_id[int(c["id"])] for c in cues]
    _write(job, final, "cues", "proofread.json")
    _write(job, final, "cues", "final.json")
    existing = _read(job, "cues", "uncertainties.json") if (job / "cues" / "uncertainties.json").is_file() else []
    # Rebuilt rather than appended, so applying again does not repeat the notes.
    kept = [u for u in existing if u.get("stage") != "proofread"]
    _write(job, kept + [{**u, "stage": "proofread"} for u in uncertainties],
           "cues", "uncertainties.json")
    result = {"cues": len(final), "fields_changed": changed, "coverage_warnings": unchecked}
    if tasks.stage_root(job, "cohere").is_dir():
        # final.json was just rebuilt from proofreading, so coherence must run again.
        result["cohere_needs_rerun"] = True
    return result


# --- glossary ---

# A minute of speech holds a whole exchange, and at that length the payload has
# about as many rows as the video has minutes.
GLOSSARY_STRETCH_SECONDS = 60.0


def _asr_stretches(words: Sequence[Mapping[str, Any]], seconds: float) -> list[dict[str, Any]]:
    """The recogniser's words in consecutive stretches, independent of any cues."""
    stretches: list[list[Mapping[str, Any]]] = []
    for word in words:
        if not stretches or float(word["start"]) - float(stretches[-1][0]["start"]) >= seconds:
            stretches.append([])
        stretches[-1].append(word)
    return [{"start": round(float(s[0]["start"]), 2), "end": round(float(s[-1]["end"]), 2),
             "text": join_words(s)} for s in stretches]


def _glossary_running(job: Path) -> bool:
    return tasks.stage_root(job, "glossary").is_dir() and not (job / "cues" / "glossary.json").is_file()


def _glossary(job: Path) -> list[dict[str, Any]]:
    """The applied glossary, or none when the job never planned one."""
    path = job / "cues" / "glossary.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    if tasks.stage_root(job, "glossary").is_dir():
        raise RuntimeError(
            "the glossary is planned but not applied. Wait for its worker, run "
            "apply-glossary, then plan this stage again."
        )
    return []


def plan_glossary(
    job: Path,
    *,
    source_language: str,
    target_language: str,
    instructions: str = "",
    page_text: str = "",
) -> dict[str, Any]:
    asr = _read(job, "asr", "words.json")
    stretches = _asr_stretches(asr["words"], GLOSSARY_STRETCH_SECONDS)
    if not stretches:
        raise RuntimeError("the ASR artifact holds no words to build a glossary from")
    tasks.reset_stage(job, "glossary")
    (job / "cues" / "glossary.json").unlink(missing_ok=True)
    directory = tasks.write_task(
        job, "glossary", 0, 1,
        instructions=prompts.glossary(
            source_language=source_language,
            target_language=target_language,
            instructions=instructions,
            page_text=page_text,
        ),
        payload="\n".join(s["text"] for s in stretches),
    )
    return tasks.plan(job, "glossary", [directory], stretches=len(stretches),
                      transcript_characters=sum(len(s["text"]) for s in stretches),
                      dispatch_with="segment")


def apply_glossary(job: Path) -> dict[str, Any]:
    directory = tasks.task_dirs(job, "glossary")[0]
    entries, problems = glossary.validate(tasks.rows(tasks.read_result(directory), "entries"))
    _write(job, entries, "cues", "glossary.json")
    transcript = join_words(_read(job, "asr", "words.json")["words"])
    measured = glossary.report(entries, transcript, {})
    return {**{key: measured[key] for key in
               ("entries", "kinds", "aliases", "brief_characters", "not_in_transcript")},
            "problems": problems}


# --- cohere ---


def plan_cohere(
    job: Path,
    *,
    source_language: str,
    target_language: str,
    instructions: str = "",
) -> dict[str, Any]:
    cues = _read(job, "cues", "proofread.json")
    entries = _glossary(job)
    tasks.reset_stage(job, "cohere")
    payload = [{"id": int(c["id"]), "source": c["source"], "translation": c["translation"]}
               for c in cues]
    directory = tasks.write_task(
        job, "cohere", 0, 1,
        instructions=prompts.cohere(
            source_language=source_language,
            target_language=target_language,
            instructions=instructions,
            glossary=glossary.brief_block(entries),
        ),
        payload=payload,
    )
    return tasks.plan(job, "cohere", [directory], cues=len(cues), glossary_entries=len(entries),
                      payload_characters=sum(len(json.dumps(r, ensure_ascii=False)) + 1
                                             for r in payload))


def apply_cohere(job: Path) -> dict[str, Any]:
    """Apply the coherence corrections to the proofread set, translations only."""
    cues = _read(job, "cues", "proofread.json")
    by_id = {int(c["id"]): dict(c) for c in cues}
    directory = tasks.task_dirs(job, "cohere")[0]
    result = tasks.read_result(directory)
    rows = [row for row in tasks.rows(result, "cues") if row.get("id") is not None]
    unknown = sorted({int(row["id"]) for row in rows} - set(by_id))
    if unknown:
        raise RuntimeError(
            f"{directory} returned cue ids that are not in the set, the first being "
            f"{unknown[:10]}. Re-dispatch it."
        )
    changed = typography = 0
    for row in rows:
        target = by_id[int(row["id"])]
        value = strip_punctuation(str(row.get("translation") or "").strip())
        if value and value != target["translation"]:
            typography += glossary.bare(value) == glossary.bare(target["translation"])
            target["translation"] = value
            changed += 1
    checked = result.get("checked") if isinstance(result, dict) else None
    raw_notes = result.get("notes") if isinstance(result, dict) else None
    notes = _normalize_uncertainties(
        {"id": n.get("id"), "question": n.get("note") or n.get("question")} if isinstance(n, dict) else n
        for n in raw_notes or []
    )
    _write(job, [by_id[int(c["id"])] for c in cues], "cues", "final.json")
    existing = _read(job, "cues", "uncertainties.json") if (job / "cues" / "uncertainties.json").is_file() else []
    kept = [u for u in existing if u.get("stage") != "cohere"]
    _write(job, kept + [{**u, "stage": "cohere"} for u in notes], "cues", "uncertainties.json")
    coverage = ([] if isinstance(checked, int) and checked >= len(cues)
                else [f"{directory.name} reported checked={checked} of {len(cues)}"])
    return {"cues": len(cues), "translations_changed": changed, "typography_only": typography,
            "notes": len(notes), "coverage_warnings": coverage}


# --- render ---


SUBTITLE_FORMATS = ("srt", "ass")


def render(job: Path, *, subtitle_format: str = "srt", font: str | None = None,
           output: Path | None = None, cues: Sequence[Mapping[str, Any]] | None = None) -> Path:
    if subtitle_format not in SUBTITLE_FORMATS:
        raise ValueError(f"unknown subtitle format {subtitle_format!r}; choose one of {SUBTITLE_FORMATS}")
    manifest = _read(job, "manifest.json")
    if cues is None:
        source = job / "cues" / "final.json"
        if not source.is_file():
            source = job / "cues" / "translated.json"
        cues = json.loads(source.read_text(encoding="utf-8"))
    output = output or job / "out" / f"{job.name}.{subtitle_format}"
    if subtitle_format == "srt":
        render_bilingual_srt(cues, output)
        return output
    media = Path(str(manifest.get("media") or ""))
    render_bilingual_ass(
        cues,
        output,
        title=str(manifest.get("title") or job.name),
        font_name=font,
        frame=media_resolution(media) if media.is_file() else None,
    )
    return output


# --- summary ---


def plan_summarize(
    job: Path,
    *,
    language: str,
    instructions: str = "",
    seconds: int = SUMMARY_SECONDS_PER_TASK,
    concurrency: int | None = None,
) -> dict[str, Any]:
    asr = _read(job, "asr", "words.json")
    segments = _transcript_segments(job, asr)
    tasks.reset_stage(job, "summarize")
    body = prompts.summarize(language=language, instructions=instructions)
    parts: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    anchor = 0.0
    for segment in segments:
        if current and float(segment["start"]) - anchor >= seconds:
            parts.append(current)
            current, anchor = [], float(segment["start"])
        current.append(segment)
    if current:
        parts.append(current)
    directories = [
        tasks.write_task(
            job, "summarize", index, len(parts),
            instructions=body,
            payload=part,
            meta={"start": part[0]["start"], "end": part[-1]["end"]},
        )
        for index, part in enumerate(parts)
    ]
    return tasks.plan(job, "summarize", directories, parts=len(parts),
                      **_wave_plan(len(parts), _concurrency(concurrency)))


# Without cues, the transcript is cut into fixed stretches so a summary worker
# still has something to cite. Thirty seconds is short enough that a citation
# points at a recognisable moment and long enough to hold a whole thought.
FALLBACK_SEGMENT_SECONDS = 30.0


def _transcript_segments(job: Path, asr: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Transcript lines to summarize, from cues when they exist and words otherwise."""
    cues_path = job / "cues" / "cues.json"
    if cues_path.is_file():
        cues = json.loads(cues_path.read_text(encoding="utf-8"))
        return [
            {"start": round(float(c["start"]), 2), "end": round(float(c["end"]), 2), "text": c["source"]}
            for c in cues
        ]
    # Not from the ASR windows: a provider that takes the whole file reports one
    # window spanning the video, which would make the entire transcript a single
    # row and leave nothing for the summary stage to split or cite.
    segments: list[dict[str, Any]] = []
    bucket: list[str] = []
    anchor = end = 0.0
    for word in asr["words"]:
        start = float(word["start"])
        if bucket and start - anchor >= FALLBACK_SEGMENT_SECONDS:
            segments.append({"start": round(anchor, 2), "end": round(end, 2),
                             "text": " ".join(bucket)})
            bucket, anchor = [], start
        if not bucket:
            anchor = start
        bucket.append(str(word["text"]))
        end = float(word["end"])
    if bucket:
        segments.append({"start": round(anchor, 2), "end": round(end, 2), "text": " ".join(bucket)})
    if not segments:
        raise RuntimeError("the ASR artifact holds no transcript segments to summarize")
    return segments


def cited_spans(text: str) -> list[tuple[float, float]]:
    """Every `(MM:SS)` citation in notes, as a one-second (start, end) span.

    The one allowed form is defined in `timestamps.CITATION`; anything else is
    not counted here and is refused by `forbidden_citations`.
    """
    return [(seconds, seconds) for _, seconds in iter_timestamps(text, include_linked=True)]


def _forbidden_note(where: str, found: Sequence[str]) -> str:
    shown = ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    return f"{where}: {shown}"


# Rows further apart than this are separate stretches: the space between them is
# silence or music with nothing to cite.
SUMMARY_ROW_GAP_SECONDS = 10.0


def uncited_stretches(
    rows: Sequence[Mapping[str, Any]], cited: Sequence[tuple[float, float]], *, limit: float
) -> list[tuple[float, float]]:
    """Runs of consecutive uncited transcript rows holding more than `limit` seconds of speech.

    A citation is written to the second, so a row counts as cited when a cited
    span overlaps its start rounded down to its end rounded up. A run is measured
    by the speech in its rows, not the clock time it spans, and a silence longer
    than SUMMARY_ROW_GAP_SECONDS between rows ends it.
    """
    def is_cited(row: Mapping[str, Any]) -> bool:
        low, high = math.floor(float(row["start"])), math.ceil(float(row["end"]))
        return any(start <= high and end >= low for start, end in cited)

    gaps: list[tuple[float, float]] = []
    run: list[Mapping[str, Any]] = []

    def close() -> None:
        if run and sum(float(r["end"]) - float(r["start"]) for r in run) > limit:
            gaps.append((float(run[0]["start"]), float(run[-1]["end"])))
        run.clear()

    for row in rows:
        if is_cited(row):
            close()
            continue
        if run and float(row["start"]) - float(run[-1]["end"]) > SUMMARY_ROW_GAP_SECONDS:
            close()
        run.append(row)
    close()
    return gaps


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60:02d}:{whole % 60:02d}"


def check_summarize_task(directory: Path) -> dict[str, Any]:
    """One part's notes, checked the way apply checks them.

    Loose spellings of a single time are rewritten to (MM:SS) in the result
    file first, since the time they name is not in doubt. What is left is a
    citation in a form that is, or a stretch of speech with no citation.
    """
    text, normalized = canonicalize_citations(tasks.read_text_result(directory))
    if normalized:
        tasks.rewrite_text_result(directory, text)
    holes: list[str] = []
    payload = directory / tasks.PAYLOAD
    if payload.is_file():
        rows = [json.loads(line) for line in payload.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        holes = [f"{_clock(start)}-{_clock(end)}" for start, end in
                 uncited_stretches(rows, cited_spans(text), limit=SUMMARY_MAX_UNCITED_SECONDS)]
    return {"task": directory.name, "text": text, "normalized": normalized,
            "misformatted": forbidden_citations(text), "holes": holes}


def apply_summarize(job: Path, *, allow_gaps: bool = False) -> dict[str, Any]:
    """Collect the notes, refusing a part that skipped a stretch of speech.

    `allow_gaps` reports the holes instead of refusing, for the case where a
    re-dispatched worker left the same stretch uncited because it really is an
    ad, a song or other speech the summary should not carry. A citation in any
    form but `(MM:SS)` is always refused; `allow_gaps` does not cover it.
    """
    notes: list[dict[str, Any]] = []
    holes: list[str] = []
    misformatted: list[str] = []
    normalized = 0
    for index, directory in enumerate(tasks.task_dirs(job, "summarize")):
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        checked = check_summarize_task(directory)
        normalized += checked["normalized"]
        if checked["misformatted"]:
            misformatted.append(_forbidden_note(directory.name, checked["misformatted"]))
        holes.extend(f"{directory.name} ({hole})" for hole in checked["holes"])
        notes.append({"part": index, "start": meta["start"], "end": meta["end"],
                      "notes": checked["text"]})
    if misformatted:
        raise RuntimeError(
            f"notes cite in a form other than (MM:SS): {'; '.join(misformatted)}. "
            f"{_ALLOWED_FORM} {FORBIDDEN_HINT} Re-dispatch those tasks with the same brief, "
            f"then apply again."
        )
    if holes and not allow_gaps:
        raise RuntimeError(
            f"notes skip stretches of the transcript with no citation: {', '.join(holes)}. "
            f"Re-dispatch those tasks with the same brief, then apply again. If the same "
            f"stretch comes back uncited and it is an ad, a song or other off-topic speech, "
            f"apply with --allow-gaps and say so in the report."
        )
    _write(job, notes, "summary", "notes.json")
    result: dict[str, Any] = {"parts": len(notes), "citations_normalized": normalized}
    if holes:
        result["uncited_stretches"] = holes
    return result


def plan_synthesize(job: Path, *, language: str, instructions: str = "") -> dict[str, Any]:
    notes = _read(job, "summary", "notes.json")
    manifest = _read(job, "manifest.json")
    duration = manifest.get("duration")
    tasks.reset_stage(job, "synthesize")
    directory = tasks.write_task(
        job, "synthesize", 0, 1,
        instructions=prompts.synthesize(
            title=str(manifest.get("title") or job.name),
            language=language,
            instructions=instructions,
            duration=duration,
        ),
        payload=notes,
    )
    return tasks.plan(job, "synthesize", [directory], parts=len(notes),
                      target_words=prompts.summary_word_target(duration))


def apply_synthesize(job: Path) -> Path:
    directory = tasks.task_dirs(job, "synthesize")[0]
    text, _ = canonicalize_citations(tasks.read_text_result(directory))
    if found := forbidden_citations(text):
        raise RuntimeError(
            f"the summary cites in a form other than (MM:SS): "
            f"{_forbidden_note(str(directory / tasks.RESULT_MARKDOWN), found)}. "
            f"{_ALLOWED_FORM} {FORBIDDEN_HINT} Re-dispatch the synthesize task with the same "
            f"brief, or have a worker correct those citations in that file, then apply again."
        )
    output = job / "out" / "summary.md"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text + "\n", encoding="utf-8")
    return output

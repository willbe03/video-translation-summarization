"""Review a finished summary in numbered sections and apply exact edits.

A summary is one Markdown document, so a reviewer of the whole thing has to
reread all of it, and a fix applied by rewriting it costs as much as writing it
again. Here the summary is kept as numbered sections, the lead before the first
`## ` heading being section 0. Review is planned in stretches of the video that
run at the same time, each with only the transcript its sections cite, and a
reviewer answers with find-and-replace edits that apply here exactly or not at
all. A round that applies edits is followed by a fresh round, so the final
summary is always one an independent reviewer passed without changes.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from vstudio import prompts, tasks
from vstudio.cues import join_words
from vstudio.timestamps import CITATION as _CITATION
from vstudio.timestamps import canonicalize_citations, forbidden_citations, iter_timestamps

SECTIONS = ("summary", "sections.json")
ROUNDS = ("summary", "reviews.jsonl")
# Reviewers at once, at most: enough to finish a long summary quickly while each
# still reads several sections in order.
MAX_REVIEW_TASKS = 6
# How much transcript around what a section cites its reviewer sees.
EVIDENCE_BEFORE = 30.0
EVIDENCE_AFTER = 90.0
# A citation this close to where its point is said is right. Reviewers who see
# exact sentence times otherwise keep nudging each other's choices, and the
# rounds never settle.
CITATION_TOLERANCE = 20.0
# A transcript row ends at a sentence end, a pause, or this length.
ROW_MAX_SECONDS = 12.0
ROW_PAUSE_SECONDS = 1.0
_SENTENCE_END = tuple("。！？!?；;….")
_CLOSERS = "”’\"'』」）)]】"


def split_sections(markdown: str) -> list[dict[str, Any]]:
    """Section 0 is everything before the first `## ` heading, empty when there is
    none; each heading outside a code fence starts the next."""
    sections: list[list[str]] = [[]]
    fenced = False
    for line in markdown.strip().splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if line.startswith("## ") and not fenced:
            sections.append([])
        sections[-1].append(line)
    return [{"id": i, "text": "\n".join(lines).strip()} for i, lines in enumerate(sections)]


def render(sections: Sequence[Mapping[str, Any]]) -> str:
    return "\n\n".join(str(s["text"]).strip() for s in sections if str(s["text"]).strip()) + "\n"


def sentence_rows(words: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Transcript rows that end at a sentence, a pause, or a dozen seconds."""
    rows: list[dict[str, Any]] = []
    bucket: list[Mapping[str, Any]] = []
    for word in words:
        if not str(word["text"]).strip():
            continue
        if bucket:
            last = bucket[-1]
            if (str(last["text"]).rstrip(_CLOSERS).endswith(_SENTENCE_END)
                    or float(word["start"]) - float(last["end"]) > ROW_PAUSE_SECONDS
                    or float(word["start"]) - float(bucket[0]["start"]) >= ROW_MAX_SECONDS):
                rows.append(_row(bucket))
                bucket = []
        bucket.append(word)
    if bucket:
        rows.append(_row(bucket))
    return rows


def _row(words: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"start": round(float(words[0]["start"]), 2), "end": round(float(words[-1]["end"]), 2),
            "text": join_words(words)}


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60:02d}:{whole % 60:02d}"


def _cited(section: Mapping[str, Any]) -> list[float]:
    return [seconds for _, seconds in iter_timestamps(str(section["text"]), include_linked=True)]


def _windows(group: Sequence[Mapping[str, Any]], *, whole_span: bool) -> list[tuple[float, float]]:
    """Stretches of transcript a group's claims rest on: each section's cited span,
    or for the lead, which cites across the video, the moments around each citation."""
    spans = []
    for section in group:
        cited = sorted(_cited(section))
        if whole_span and cited:
            spans.append((cited[0] - EVIDENCE_BEFORE, cited[-1] + EVIDENCE_AFTER))
        else:
            spans.extend((t - EVIDENCE_BEFORE, t + EVIDENCE_AFTER) for t in cited)
    merged: list[list[float]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(a, b) for a, b in merged]


def _groups(body: list[dict[str, Any]], count: int) -> list[list[dict[str, Any]]]:
    """Consecutive sections in about equal amounts of text."""
    total = sum(len(s["text"]) for s in body)
    groups: list[list[dict[str, Any]]] = [[]]
    filled = 0
    for section in body:
        if groups[-1] and filled >= total * len(groups) / count and len(groups) < count:
            groups.append([])
        groups[-1].append(section)
        filled += len(section["text"])
    return groups


def load_sections(job: Path) -> list[dict[str, Any]]:
    path = job.joinpath(*SECTIONS)
    if not path.is_file():
        raise RuntimeError(f"{path} does not exist yet. Run apply-synthesize first.")
    return json.loads(path.read_text(encoding="utf-8"))


def fingerprint(sections: Sequence[Mapping[str, Any]]) -> str:
    """Identifies the text a review was planned against."""
    return hashlib.sha256(json.dumps([s["text"] for s in sections], ensure_ascii=False)
                          .encode("utf-8")).hexdigest()[:16]


def retire_reviews(job: Path) -> None:
    """A new draft starts its review from round 1; earlier rounds are kept aside."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for name in ("reviews.jsonl", "reviews"):
        path = job / "summary" / name
        if path.exists():
            path.rename(path.with_name(f"{path.stem}-before-{stamp}{path.suffix}"))
    tasks.reset_stage(job, "review")


def write_sections(job: Path, sections: Sequence[Mapping[str, Any]]) -> Path:
    path = job.joinpath(*SECTIONS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(list(sections), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    output = job / "out" / "summary.md"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(sections), encoding="utf-8")
    return output


def _round(job: Path) -> int:
    path = job.joinpath(*ROUNDS)
    return 1 + (len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0)


def plan_review(job: Path, *, language: str, instructions: str = "",
                concurrency: int | None = None) -> dict[str, Any]:
    sections = load_sections(job)
    words = json.loads((job / "asr" / "words.json").read_text(encoding="utf-8"))["words"]
    rows = sentence_rows(words)
    lead, body = sections[0], sections[1:]
    count = max(1, min(len(body), concurrency or MAX_REVIEW_TASKS, MAX_REVIEW_TASKS))
    groups = ([[lead]] if lead["text"] else []) + (_groups(body, count) if body else [])
    tasks.reset_stage(job, "review")
    round_number = _round(job)
    body_text = prompts.review(language=language, instructions=instructions)
    directories = []
    for index, group in enumerate(groups):
        windows = _windows(group, whole_span=group[0]["id"] != 0)
        # A group that cites nothing is checked against the brief alone.
        evidence = [r for r in rows if any(a <= r["end"] and r["start"] <= b for a, b in windows)]
        # The opening restates the body, so its reviewer sees the body read only.
        context = body if group[0]["id"] == 0 else []
        payload = ([{"kind": "section", "id": s["id"], "text": s["text"]} for s in group]
                   + [{"kind": "context", "id": s["id"], "text": s["text"]} for s in context]
                   + [{"kind": "transcript", "start": r["start"], "end": r["end"], "text": r["text"]}
                      for r in evidence])
        directories.append(tasks.write_task(
            job, "review", index, len(groups), instructions=body_text, payload=payload,
            meta={"sections": [s["id"] for s in group], "round": round_number,
                  "fingerprint": fingerprint(sections)}))
    return tasks.plan(job, "review", directories, round=round_number, sections=len(sections))


def _edits(directory: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """The result's verdict and edits, and what is wrong with them."""
    try:
        value = tasks.read_result(directory)
    except RuntimeError as exc:
        return None, [str(exc)]
    if not isinstance(value, dict) or value.get("verdict") not in ("pass", "fix") \
            or not isinstance(value.get("edits"), list):
        return None, ['the result is not {"verdict": "pass" or "fix", "edits": [...]}']
    found = []
    if value["verdict"] == "pass" and value["edits"]:
        found.append("verdict pass with edits listed")
    if value["verdict"] == "fix" and not value["edits"]:
        found.append("verdict fix with no edits")
    return value, found


def check_review_task(directory: Path) -> dict[str, Any]:
    """Whether one reviewer's edits can be applied as written, for run-workers."""
    value, found = _edits(directory)
    if value is not None:
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        owned = set(meta["sections"])
        sections = load_sections(directory.parent.parent.parent)
        if meta.get("fingerprint") != fingerprint(sections):
            return {"misformatted": [], "holes": [], "normalized": 0,
                    "problems": ["the summary changed after this review was planned; run plan-review"]}
        texts = {s["id"]: s["text"] for s in sections}
        # Checked in order against the text as each earlier edit leaves it,
        # the way apply-review will make them.
        for number, edit in enumerate(value["edits"], 1):
            problems = _edit_problems(edit, owned, texts)
            found.extend(f"edit {number}: {problem}" for problem in problems)
            if not problems:
                texts[edit["section"]] = texts[edit["section"]].replace(
                    edit["find"], canonicalize_citations(edit["replace"])[0], 1)
    return {"misformatted": [], "holes": [], "problems": found, "normalized": 0}


def _edit_problems(edit: Any, owned: set[int], texts: Mapping[int, str]) -> list[str]:
    if not isinstance(edit, dict) or not isinstance(edit.get("find"), str) \
            or not isinstance(edit.get("replace"), str) or not isinstance(edit.get("section"), int):
        return ['not {"section": N, "find": "...", "replace": "..."}']
    if edit["section"] not in owned:
        return [f"section {edit['section']} is not one of this task's sections"]
    if not edit["find"]:
        return ["find is empty"]
    occurrences = texts.get(edit["section"], "").count(edit["find"])
    if occurrences != 1:
        return [f"find occurs {occurrences} times in section {edit['section']}; copy a "
                f"stretch that occurs exactly once"]
    replace, _ = canonicalize_citations(edit["replace"])
    if bad := forbidden_citations(replace):
        return [f"replace cites in a form other than (MM:SS): {', '.join(bad[:3])}"]
    return []


def _nudge(edit: Mapping[str, Any]) -> bool:
    """An edit that only moves citations later, each in place and by no more than
    the tolerance: the old one already pointed just before its point."""
    find, replace = str(edit["find"]), canonicalize_citations(str(edit["replace"]))[0]
    shape = lambda text: "".join(_CITATION.sub("\0", text).split())
    if shape(find) != shape(replace):
        return False
    old = [s for _, s in iter_timestamps(find, include_linked=True)]
    new = [s for _, s in iter_timestamps(replace, include_linked=True)]
    return bool(old) and len(old) == len(new) and all(
        0 <= n - o <= CITATION_TOLERANCE for o, n in zip(old, new))


def apply_review(job: Path) -> dict[str, Any]:
    directories = tasks.task_dirs(job, "review")
    results = []
    broken = []
    for directory in directories:
        value, found = _edits(directory)
        if found:
            broken.append(f"{directory.name}: {'; '.join(found)}")
        results.append((directory, value))
    if broken:
        raise RuntimeError(f"review results that cannot be read: {', '.join(broken)}. "
                           f"Re-dispatch those tasks, then apply again.")
    sections = load_sections(job)
    marker = tasks.stage_root(job, "review") / "applied"
    if marker.is_file():
        raise RuntimeError("this review round is already applied; run plan-review for the next one")
    stale = [d.name for d, _ in results
             if json.loads((d / "meta.json").read_text(encoding="utf-8")).get("fingerprint")
             != fingerprint(sections)]
    if stale:
        raise RuntimeError(f"the summary changed after tasks {', '.join(stale)} were planned; "
                           f"run plan-review again rather than applying them")
    texts = {s["id"]: s["text"] for s in sections}
    applied, nudges, rejected = 0, 0, []
    round_number = 0
    for directory, value in results:
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        round_number = meta["round"]
        for edit in value["edits"]:
            if problems := _edit_problems(edit, set(meta["sections"]), texts):
                rejected.append({"task": directory.name, "section": edit.get("section"),
                                 "find": str(edit.get("find"))[:80], "problem": problems[0]})
                continue
            if _nudge(edit):
                nudges += 1
                continue
            replace, _ = canonicalize_citations(edit["replace"])
            texts[edit["section"]] = texts[edit["section"]].replace(edit["find"], replace, 1)
            applied += 1
    for section in sections:
        section["text"] = texts[section["id"]]
    output = write_sections(job, sections)
    archive = job / "summary" / "reviews" / f"round-{round_number}"
    archive.mkdir(parents=True, exist_ok=True)
    for directory, _ in results:
        source = next((p for p in (directory / tasks.RESULT_JSON, directory / tasks.RESULT_MARKDOWN)
                       if p.is_file()), None)
        if source:
            shutil.copyfile(source, archive / f"{directory.name}{source.suffix}")
    verdict = "pass" if not applied and not rejected else "fix"
    record = {"round": round_number, "verdict": verdict, "applied": applied,
              "rejected": len(rejected), "within_tolerance": nudges, "at": round(time.time(), 3)}
    with job.joinpath(*ROUNDS).open("a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
    marker.write_text(str(round_number), encoding="utf-8")
    result: dict[str, Any] = {"round": round_number, "verdict": verdict, "edits_applied": applied,
                              "citations_within_tolerance": nudges, "summary": str(output)}
    if rejected:
        result["edits_rejected"] = rejected
    result["next"] = ("done: this round passed the summary unchanged" if verdict == "pass"
                      else "plan-review again: a changed summary needs a fresh round")
    return result

"""Reviewing a summary in numbered sections and applying exact edits."""

import json

import pytest

from vstudio import cli, review, tasks

SUMMARY = """# A talk

The talk covers two things (00:05) (10:00).

## First topic

He tested it at home (00:05). It took 10 ms (00:40).

## Second topic

A viewer asked about price (10:00). He said it costs more (10:20).

## Third topic

He ends with thanks (20:00)."""


def words(spec):
    """Words from (start, text) pairs, each a third of a second long."""
    return [{"index": i, "text": t, "start": s, "end": s + 0.3} for i, (s, t) in enumerate(spec)]


@pytest.fixture
def summarized(job):
    spoken = [(5.0, "tested"), (5.4, "at"), (5.8, "home."), (40.0, "ten"), (40.4, "ms."),
              (300.0, "far"), (300.4, "away."), (600.0, "price?"), (620.0, "costs"), (620.4, "more."),
              (1200.0, "thanks.")]
    (job / "asr").mkdir()
    (job / "asr" / "words.json").write_text(json.dumps({"words": words(spoken)}))
    review.write_sections(job, review.split_sections(SUMMARY))
    return job


def test_the_lead_is_section_zero_and_each_heading_starts_a_section():
    sections = review.split_sections(SUMMARY)
    assert [s["id"] for s in sections] == [0, 1, 2, 3]
    assert sections[0]["text"].startswith("# A talk") and sections[2]["text"].startswith("## Second")
    assert review.render(sections).strip() == SUMMARY.strip()
    no_lead = review.split_sections("## Only\n\nbody\n\n```\n## not a heading\n```")
    assert no_lead[0]["text"] == "" and no_lead[1]["text"].endswith("## not a heading\n```")
    assert len(no_lead) == 2


def test_rows_end_at_a_sentence_a_pause_or_twelve_seconds():
    rows = review.sentence_rows(words([(0, "一句"), (0.3, "话。"), (0.6, "next"), (3.0, "after"),
                                        (3.3, "pause")] + [(3.6 + i, "w") for i in range(14)]))
    assert [r["text"] for r in rows[:2]] == ["一句话。", "next"]
    assert rows[2]["text"] == "after pause" + " w" * 12 and rows[2]["start"] == 3.0
    assert rows[3]["text"] == "w w" and len(rows) == 4


def test_review_runs_in_stretches_with_only_the_transcript_they_cite(summarized):
    plan = review.plan_review(summarized, language="English", concurrency=2)
    assert plan["stage"] == "review" and plan["round"] == 1 and plan["agent"] == "vstudio-worker-deep"
    directories = tasks.task_dirs(summarized, "review")
    metas = [json.loads((d / "meta.json").read_text())["sections"] for d in directories]
    assert metas == [[0], [1, 2], [3]] or metas == [[0], [1], [2, 3]]
    first = [json.loads(line) for line in (directories[1] / "payload.jsonl").read_text().splitlines()]
    said = [r["text"] for r in first if r["kind"] == "transcript"]
    assert "tested at home." in said and "far away." not in said
    lead = [json.loads(line) for line in (directories[0] / "payload.jsonl").read_text().splitlines()]
    assert {r["text"] for r in lead if r["kind"] == "transcript"} == {"tested at home.", "ten ms.", "price?", "costs more."}
    assert "result.json" in (directories[0] / "brief.md").read_text()


def write(directory, value):
    (directory / "result.json").write_text(json.dumps(value))


def test_a_reviewer_result_is_checked_before_it_is_applied(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    first, body = tasks.task_dirs(summarized, "review")[:2]
    write(body, {"verdict": "pass", "edits": []})
    assert review.check_review_task(body)["problems"] == []
    for bad, why in [
        ({"verdict": "ok", "edits": []}, "not"),
        ({"verdict": "fix", "edits": []}, "no edits"),
        ({"verdict": "fix", "edits": [{"section": 3, "find": "thanks", "replace": "x"}]}, "not one of"),
        ({"verdict": "fix", "edits": [{"section": 1, "find": "nowhere", "replace": "x"}]}, "0 times"),
        ({"verdict": "fix", "edits": [{"section": 1, "find": "(00:", "replace": "x"}]}, "2 times"),
        ({"verdict": "fix", "edits": [{"section": 1, "find": "10 ms", "replace": "(00:40-00:45)"}]}, "MM:SS"),
    ]:
        write(body, bad)
        assert any(why in p for p in review.check_review_task(body)["problems"]), bad


def test_edits_apply_exactly_and_a_changed_summary_needs_another_round(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    directories = tasks.task_dirs(summarized, "review")
    for directory in directories:
        write(directory, {"verdict": "pass", "edits": []})
    write(directories[2], {"verdict": "fix", "edits": [
        {"section": 2, "find": "He said it costs more (10:20)",
         "replace": "The viewer said it costs more （10：20）", "reason": "the viewer said it"},
        {"section": 2, "find": "missing text", "replace": "x"},
    ]})
    result = review.apply_review(summarized)
    assert result["verdict"] == "fix" and result["edits_applied"] == 1
    assert result["edits_rejected"][0]["problem"].startswith("find occurs 0 times")
    text = (summarized / "out" / "summary.md").read_text()
    assert "The viewer said it costs more (10:20)" in text and "He tested it at home" in text
    assert review.load_sections(summarized)[2]["text"].endswith("costs more (10:20).")
    assert (summarized / "summary" / "reviews" / "round-1" / "002.json").is_file()

    again = review.plan_review(summarized, language="English", concurrency=3)
    assert again["round"] == 2
    for directory in tasks.task_dirs(summarized, "review"):
        write(directory, {"verdict": "pass", "edits": []})
    final = review.apply_review(summarized)
    assert final["verdict"] == "pass" and final["next"].startswith("done")
    log = [json.loads(line) for line in (summarized / "summary" / "reviews.jsonl").read_text().splitlines()]
    assert [r["verdict"] for r in log] == ["fix", "pass"]


def test_an_unreadable_result_stops_apply_and_names_the_task(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    directories = tasks.task_dirs(summarized, "review")
    write(directories[0], {"verdict": "pass"})
    with pytest.raises(RuntimeError, match="000"):
        review.apply_review(summarized)


def test_the_commands_link_the_reviewed_summary(summarized, capsys):
    from vstudio import jobs
    manifest = jobs.read_manifest(summarized)
    jobs.write_manifest(summarized, {**manifest, "url": "https://www.youtube.com/watch?v=x",
                                     "site": "Youtube", "duration": 1300.0})
    assert cli.main(["plan-review", str(summarized), "--concurrency", "3"]) == 0
    capsys.readouterr()
    for directory in tasks.task_dirs(summarized, "review"):
        write(directory, {"verdict": "pass", "edits": []})
    assert cli.main(["apply-review", str(summarized)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "pass" and report["timestamps_linked"] == 7
    assert "[(00:05)](https://www.youtube.com/watch?v=x&t=5s)" in (summarized / "out" / "summary.md").read_text()
    entries = json.loads((summarized / "timing.json").read_text())
    assert {"apply-review", "dispatch-review"} <= {e["step"] for e in entries}

def test_the_opening_is_checked_with_the_body_shown_read_only(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    lead, body = tasks.task_dirs(summarized, "review")[:2]
    rows = [json.loads(line) for line in (lead / "payload.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows if r["kind"] == "context"] == [1, 2, 3]
    assert not any(json.loads(line)["kind"] == "context"
                   for line in (body / "payload.jsonl").read_text().splitlines())
    write(lead, {"verdict": "fix", "edits": [{"section": 2, "find": "A viewer", "replace": "x"}]})
    assert any("not one of" in p for p in review.check_review_task(lead)["problems"])


def test_moving_a_citation_by_a_few_seconds_is_not_a_change(summarized):
    def round_with(edits):
        review.plan_review(summarized, language="English", concurrency=3)
        directories = tasks.task_dirs(summarized, "review")
        for directory in directories:
            write(directory, {"verdict": "pass", "edits": []})
        write(directories[1], {"verdict": "fix", "edits": edits})
        return review.apply_review(summarized)

    result = round_with([{"section": 1, "find": "at home (00:05)", "replace": "at home （00：15）"},
                         {"section": 1, "find": "10 ms (00:40)", "replace": "10 ms (01:30)"}])
    assert result["edits_applied"] == 1 and result["citations_within_tolerance"] == 1
    assert "at home (00:05)" in (summarized / "out" / "summary.md").read_text()
    assert round_with([{"section": 1, "find": "at home (00:05)",
                        "replace": "at home (00:12)"}])["verdict"] == "pass"
    for edits in ([{"section": 1, "find": "at home (00:05)", "replace": "at home (00:05) (00:15)"}],
                  [{"section": 1, "find": " (00:15)", "replace": ""}],
                  [{"section": 1, "find": "(00:05). It took 10 ms (01:30)",
                    "replace": "(01:30). It took 10 ms (00:05)"}],
                  [{"section": 1, "find": "home (01:30). It took", "replace": "home. It took (01:30)"}],
                  [{"section": 1, "find": "(00:05)", "replace": "(00:01)"}]):
        assert round_with(edits)["edits_applied"] == 1, edits


def test_a_round_applies_once_and_only_to_the_text_it_was_planned_on(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    directories = tasks.task_dirs(summarized, "review")
    for directory in directories:
        write(directory, {"verdict": "pass", "edits": []})
    review.apply_review(summarized)
    with pytest.raises(RuntimeError, match="already applied"):
        review.apply_review(summarized)
    review.plan_review(summarized, language="English", concurrency=3)
    sections = review.load_sections(summarized)
    sections[1]["text"] += " Changed."
    review.write_sections(summarized, sections)
    for directory in tasks.task_dirs(summarized, "review"):
        write(directory, {"verdict": "pass", "edits": []})
    assert any("changed after" in p for p in review.check_review_task(directories[1])["problems"])
    with pytest.raises(RuntimeError, match="changed after"):
        review.apply_review(summarized)


def test_edits_in_one_result_are_checked_in_order(summarized):
    review.plan_review(summarized, language="English", concurrency=3)
    body = tasks.task_dirs(summarized, "review")[1]
    write(body, {"verdict": "fix", "edits": [
        {"section": 1, "find": "He tested it at home", "replace": "He tried it"},
        {"section": 1, "find": "tested it at home", "replace": "x"}]})
    assert any(p.startswith("edit 2") for p in review.check_review_task(body)["problems"])


def test_a_new_draft_starts_its_review_over(summarized):
    from vstudio import pipeline
    review.plan_review(summarized, language="English", concurrency=3)
    for directory in tasks.task_dirs(summarized, "review"):
        write(directory, {"verdict": "pass", "edits": []})
    review.apply_review(summarized)
    tasks.reset_stage(summarized, "synthesize")
    directory = tasks.write_task(summarized, "synthesize", 0, 1, instructions="x", payload=[{"a": 1}])
    (directory / "result.md").write_text(SUMMARY.replace("thanks", "goodbye"))
    pipeline.apply_synthesize(summarized)
    assert not (summarized / "summary" / "reviews.jsonl").exists()
    assert list((summarized / "summary").glob("reviews-before-*.jsonl"))
    assert not tasks.stage_root(summarized, "review").exists()
    assert review.plan_review(summarized, language="English")["round"] == 1


def test_a_quoted_sentence_end_still_ends_a_row():
    rows = review.sentence_rows(words([(0, 'He'), (0.3, 'said "stop."'), (0.6, ""), (0.9, "Then")]))
    assert [r["text"] for r in rows] == ['He said "stop."', "Then"]

"""Checking one worker's result as it ends, and what that leaves for timing."""

import json

import pytest

from conftest import write_result
from vstudio import cli, pipeline, tasks


def _rows(count):
    return [{"start": i * 30.0 + 0.4, "end": (i + 1) * 30.0 - 0.2, "text": f"row {i}"}
            for i in range(count)]


@pytest.fixture
def part(transcribed):
    pipeline.plan_summarize(transcribed, language="English")
    directory = tasks.task_dirs(transcribed, "summarize")[0]
    (directory / "payload.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in _rows(6)), encoding="utf-8")
    return directory


def check(path, capsys, *extra):
    code = cli.main(["check-task", str(path), *extra])
    return code, json.loads(capsys.readouterr().out)


def test_a_good_result_passes_after_its_loose_citations_are_rewritten(part, capsys):
    write_result(part, {"notes": "a （00：00） b (00:30) c (01:00) d (01:30) e (02:00) f (02:30)"})
    code, report = check(part / "brief.md", capsys, "--started", "1000")
    assert code == 0 and report["ok"] and report["attempt"] == 1
    assert report["citations_normalized"] == 1
    assert json.loads((part / "result.json").read_text())["notes"].startswith("a (00:00) b")
    row = json.loads((part.parent / tasks.ATTEMPTS).read_text())
    assert row["task"] == part.name and row["ok"] and row["started"] == 1000.0


def test_a_bad_result_fails_and_a_retry_counts_as_a_second_attempt(part, transcribed, capsys):
    write_result(part, {"notes": "a (00:00-01:30)"})
    code, report = check(part, capsys)
    assert code == 1 and not report["ok"]
    assert any("(00:00-01:30)" in p for p in report["problems"])
    assert any("no citation" in p for p in report["problems"])
    write_result(part, {"notes": "a (00:00) b (00:30) c (01:00) d (01:30) e (02:00) f (02:30)"})
    code, report = check(part, capsys)
    assert code == 0 and report["attempt"] == 2
    timing = tasks.dispatch_timing(transcribed, "summarize")
    assert timing["attempts"] == 2 and timing["retried"] == part.name


def test_a_missing_result_is_logged_and_reported(part, capsys):
    assert cli.main(["check-task", str(part)]) == 1
    assert "did not write its answer" in capsys.readouterr().err
    assert json.loads((part.parent / tasks.ATTEMPTS).read_text())["ok"] is False


def test_a_stage_without_a_task_check_says_to_run_apply(transcribed, capsys):
    directory = transcribed / "tasks" / "translate" / "000"
    directory.mkdir(parents=True)
    (directory / "brief.md").write_text("translate")
    assert cli.main(["check-task", str(directory)]) == 1
    assert "apply-translate" in capsys.readouterr().err
    assert cli.main(["check-task", str(directory / "brief.mdx")]) == 1
    assert "not a task" in capsys.readouterr().err


GOOD = "a (00:00) b (00:30) c (01:00) d (01:30) e (02:00) f (02:30)"


def test_a_worker_that_writes_json_can_still_be_retried(part, capsys):
    write_result(part, {"notes": "a （00：00） only"})
    assert check(part, capsys)[0] == 1
    assert not (part / "result.md").exists(), "the fix goes back into the file the worker wrote"
    assert json.loads((part / "result.json").read_text())["notes"] == "a (00:00) only"
    write_result(part, {"notes": GOOD})
    code, report = check(part, capsys)
    assert code == 0 and report["attempt"] == 2


def test_a_rewrite_keeps_the_time_the_worker_finished(part, capsys):
    import os

    (part / "result.md").write_text(GOOD.replace("(00:00)", "（00：00）"))
    os.utime(part / "result.md", (1400.0, 1400.0))
    assert check(part, capsys, "--started", "1000")[0] == 0
    assert (part / "result.md").stat().st_mtime == 1400.0
    row = json.loads((part.parent / tasks.ATTEMPTS).read_text())
    assert row["finished"] == 1400.0 and row["seconds"] == 400.0


def test_checking_the_same_answer_twice_is_not_a_retry(part, transcribed, capsys):
    write_result(part, {"notes": GOOD})
    check(part, capsys)
    check(part, capsys)
    timing = tasks.dispatch_timing(transcribed, "summarize")
    assert timing["attempts"] == 2 and "retried" not in timing

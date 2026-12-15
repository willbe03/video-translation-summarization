"""The worker pool: a harness command per brief, a fixed number at a time."""

import json
import sys
import threading
import time

import pytest

from conftest import write_result
from vstudio import agents, cli, pipeline, pool, tasks

GOOD = "a (00:00) b (00:30) c (01:00) d (01:30) e (02:00) f (02:30)"

# A stand-in worker: reads its brief path, sleeps, writes a result the brief's
# directory names. Behaviour per task comes from a JSON file beside the stage.
WORKER = r'''
import json, sys, time, pathlib
brief = pathlib.Path(sys.argv[1]); task = brief.parent
plan = json.loads((task.parent / "fake-plan.json").read_text())
step = plan.get(task.name, {})
log = task.parent / "fake-calls.jsonl"
with log.open("a") as out:
    out.write(json.dumps({"task": task.name, "argv": sys.argv[2:], "start": time.time()}) + "\n")
attempt = sum(1 for line in log.read_text().splitlines() if json.loads(line)["task"] == task.name)
sleeps = step.get("sleeps", [step.get("sleep", 0.05)])
time.sleep(sleeps[min(attempt, len(sleeps)) - 1])
answers = step.get("answers", [step.get("answer", "DEFAULT")])
answer = answers[min(attempt, len(answers)) - 1]
if answer is not None:
    (task / "result.md").write_text(answer)
sys.exit(step.get("exit", 0))
'''


def _rows(count):
    return [{"start": i * 30.0 + 0.4, "end": (i + 1) * 30.0 - 0.2, "text": f"row {i}"}
            for i in range(count)]


@pytest.fixture
def stage(transcribed, tmp_path):
    """Four summarize tasks with six rows each, and a fake worker script."""
    tasks.reset_stage(transcribed, "summarize")
    directories = [tasks.write_task(transcribed, "summarize", i, 4, instructions="take notes",
                                    payload=_rows(6), meta={"start": 0.4, "end": 179.8})
                   for i in range(4)]
    tasks.plan(transcribed, "summarize", directories)
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    root = tasks.stage_root(transcribed, "summarize")
    template = f"{sys.executable} {script} {{brief}} --model {{model}} --thinking {{effort}} --sp {{worker_prompt}}"

    def run(plan, **options):
        (root / "fake-plan.json").write_text(json.dumps(
            {d.name: {"answer": GOOD, **plan.get(d.name, {})} for d in directories}))
        return pool.run_stage(transcribed, "summarize", template=template, **options)

    run.root, run.directories = root, directories
    return run


def calls(root):
    return [json.loads(line) for line in (root / "fake-calls.jsonl").read_text().splitlines()]


def test_every_brief_runs_once_with_the_stage_tier_and_worker_prompt(stage, monkeypatch):
    monkeypatch.setenv(agents.tier_env_name("standard"), "azure/DeepSeek-V4-Flash/high")
    result = stage({}, concurrency=8)
    assert result["ok"] and result["attempts"] == len(stage.directories) and not result["failed"]
    seen = calls(stage.root)
    assert sorted(c["task"] for c in seen) == [d.name for d in stage.directories]
    argv = seen[0]["argv"]
    assert argv[:4] == ["--model", "azure/DeepSeek-V4-Flash", "--thinking", "high"]
    assert argv[5] == agents.SYSTEM_PROMPT


def test_a_free_slot_is_refilled_without_waiting_for_the_slow_worker(stage):
    first = stage.directories[0].name
    stage({first: {"sleep": 3.0}}, concurrency=2)
    starts = {c["task"]: c["start"] for c in calls(stage.root)}
    others = sorted(v for k, v in starts.items() if k != first)
    # Each stand-in is a new Python process, so allow for slow starts on a busy machine.
    assert others[-1] - starts[first] < 2.5, "the last brief waited for the slow first one"


def test_no_more_than_the_limit_run_at_once(stage):
    stage({d.name: {"sleep": 0.3} for d in stage.directories}, concurrency=2)
    starts = sorted(c["start"] for c in calls(stage.root))
    assert starts[2] - starts[0] >= 0.25


def test_a_refused_part_is_run_again_and_counted_as_retried(stage, transcribed):
    bad = stage.directories[1].name
    result = stage({bad: {"answers": ["a (00:00-02:30)", GOOD]}}, concurrency=4)
    assert result["ok"] and result["retried"] == [bad]
    assert [c["task"] for c in calls(stage.root)].count(bad) == 2
    timing = tasks.dispatch_timing(transcribed, "summarize")
    assert timing["retried"] == bad


def test_a_part_still_refused_after_its_retries_is_reported_with_its_log(stage):
    bad = stage.directories[0].name
    result = stage({bad: {"answer": "nothing cited", "exit": 3}}, concurrency=4, retries=1)
    assert not result["ok"]
    [failure] = result["failed"]
    assert failure["task"] == bad and "no citation" in failure["problem"]
    assert failure["log"].endswith("worker-2.log")
    assert [c["task"] for c in calls(stage.root)].count(bad) == 2


def test_a_worker_that_writes_nothing_new_fails_even_if_an_old_result_is_there(stage):
    target = stage.directories[0]
    (target / "result.md").write_text("a (00:00-02:30)")
    old = time.time() - 60
    import os
    os.utime(target / "result.md", (old, old))
    result = stage({target.name: {"answer": None}}, concurrency=4, retries=0, rerun=True)
    assert not result["ok"] and "did not write" in result["failed"][0]["problem"]


def test_a_rerun_skips_parts_that_already_pass(stage):
    for directory in stage.directories[1:]:
        (directory / "result.md").write_text(GOOD)
    result = stage({}, concurrency=4)
    assert result["skipped"] == len(stage.directories) - 1
    assert [c["task"] for c in calls(stage.root)] == [stage.directories[0].name]


def test_a_hung_worker_is_killed_at_the_timeout(stage):
    slow = stage.directories[0].name
    began = time.monotonic()
    result = stage({slow: {"sleep": 30}}, concurrency=4, retries=0, timeout=1)
    assert time.monotonic() - began < 10
    assert "timed out" in result["failed"][0]["problem"]


def test_a_template_without_the_brief_is_refused(transcribed):
    pipeline.plan_summarize(transcribed, language="English")
    with pytest.raises(RuntimeError, match=r"\{brief\}"):
        pool.run_stage(transcribed, "summarize", template="pi -p hello")


def test_the_command_comes_from_the_config_and_the_cli_reports(stage, transcribed, monkeypatch, capsys):
    import shlex
    script = stage.root.parent.parent.parent / "worker.py"
    (stage.root / "fake-plan.json").write_text(json.dumps({}))
    monkeypatch.setenv(pool.COMMAND_ENV, f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{brief}}")
    for directory in stage.directories:
        (directory / "result.md").unlink(missing_ok=True)
    (stage.root / "fake-plan.json").write_text(json.dumps(
        {d.name: {"answer": GOOD} for d in stage.directories}))
    assert cli.main(["run-workers", str(transcribed), "summarize", "--concurrency", "4"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["tasks"] == len(stage.directories)
    entries = json.loads((transcribed / "timing.json").read_text())
    assert entries[-1]["step"] == "workers-summarize" and entries[-1]["tasks"] == len(stage.directories)


def test_a_provider_qualified_tier_keeps_its_slashes_and_case():
    assert agents.parse_tier("azure/DeepSeek-V4-Flash-0731/high") == ("azure/DeepSeek-V4-Flash-0731", "high")
    assert agents.parse_tier("Opus/HIGH") == ("opus", "high")


def test_a_refusal_counts_as_a_failure_and_is_run_again(stage):
    bad = stage.directories[2].name
    result = stage({bad: {"answers": ['{"error": "payload unreadable"}', GOOD]}}, concurrency=4)
    assert result["ok"] and result["retried"] == [bad]


def test_a_rerun_does_not_skip_a_refusal(stage):
    for directory in stage.directories:
        (directory / "result.md").write_text(GOOD)
    (stage.directories[3] / "result.md").write_text('{"error": "could not read"}')
    result = stage({}, concurrency=4)
    assert result["skipped"] == 3 and [c["task"] for c in calls(stage.root)] == [stage.directories[3].name]


def test_a_retry_that_writes_nothing_is_not_mistaken_for_the_first_answer(stage):
    bad = stage.directories[0].name
    result = stage({bad: {"answers": ["a (00:00-02:30)", None], "sleep": 0.01}},
                   concurrency=4, retries=1)
    assert "did not write a new result" in result["failed"][0]["problem"]


def test_logs_from_an_earlier_run_are_kept(stage):
    bad = stage.directories[0].name
    stage({bad: {"answer": "nothing cited"}}, concurrency=4, retries=0)
    result = stage({bad: {"answer": "still nothing"}}, concurrency=4, retries=0, only=[bad])
    assert result["failed"][0]["log"].endswith("worker-2.log")
    assert (stage.directories[0] / "worker-1.log").exists()


def test_sigterm_stops_the_workers_it_started(stage, tmp_path):
    import os
    import signal
    import subprocess

    runner = tmp_path / "runner.py"
    runner.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from vstudio import pool\n"
        "pool.run_stage(Path(sys.argv[1]), 'summarize', template=sys.argv[2], concurrency=4)\n")
    plan = {d.name: {"sleep": 30, "answer": GOOD} for d in stage.directories}
    (stage.root / "fake-plan.json").write_text(json.dumps(plan))
    script = tmp_path / "worker.py"
    template = f"{sys.executable} {script} {{brief}}"
    process = subprocess.Popen([sys.executable, str(runner), str(stage.root.parent.parent), template])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if (stage.root / "fake-calls.jsonl").is_file() and len(calls(stage.root)) == 4:
            break
        time.sleep(0.1)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=10) == 128 + signal.SIGTERM
    time.sleep(0.3)
    survivors = subprocess.run(["pgrep", "-f", str(script)], capture_output=True, text=True).stdout
    assert survivors.strip() == "", "workers outlived vstudio"


def test_a_template_with_quotes_survives_the_config_file(monkeypatch, tmp_path, capsys):
    from vstudio import jobs
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for template in ["pi -p '{brief}'", "'/opt/my pi/pi' -p {brief}", 'pi -p "{brief}"']:
        monkeypatch.delenv(pool.COMMAND_ENV, raising=False)
        assert cli.main(["configure", "--worker-command", template]) == 0
        capsys.readouterr()
        assert jobs.load_config()[pool.COMMAND_ENV] == template
        assert pool.command(template, tmp_path / "b.md", model="m", effort="e")[-1].endswith("b.md")
    assert cli.main(["configure", "--worker-command", "pi -p '{brief}"]) == 1
    assert "does not parse" in capsys.readouterr().err


def test_concurrency_must_be_positive(stage):
    with pytest.raises(RuntimeError, match="at least 1"):
        stage({}, concurrency=0)


def test_a_refusal_fails_a_stage_without_a_task_check(transcribed, tmp_path):
    tasks.reset_stage(transcribed, "translate")
    directories = [tasks.write_task(transcribed, "translate", i, 2, instructions="translate",
                                    payload=[{"id": i, "text": "hi"}]) for i in range(2)]
    tasks.plan(transcribed, "translate", directories)
    root = tasks.stage_root(transcribed, "translate")
    (root / "fake-plan.json").write_text(json.dumps(
        {"000": {"answers": ['{"error": "no payload"}', "line"]}, "001": {"answer": "line"}}))
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    result = pool.run_stage(transcribed, "translate", template=f"{sys.executable} {script} {{brief}}",
                            concurrency=2)
    assert result["ok"] and result["retried"] == ["000"]


def test_a_cheap_worker_far_slower_than_the_rest_is_restarted_once(stage):
    slow = stage.directories[0].name
    plans = {d.name: {"sleep": 0.05} for d in stage.directories}
    plans[slow] = {"sleeps": [30, 0.05]}
    began = time.monotonic()
    result = stage(plans, concurrency=4, stall_floor=0.5)
    assert time.monotonic() - began < 10
    assert result["ok"] and result["restarted"] == [slow] and result["retried"] == [slow]
    rows = [json.loads(line) for line in (stage.root / tasks.ATTEMPTS).read_text().splitlines()]
    stopped = [r for r in rows if r["task"] == slow and not r["ok"]]
    assert len(stopped) == 1 and "slower than" in stopped[0]["problem"]


def test_negative_stall_settings_are_refused(stage):
    with pytest.raises(RuntimeError, match="negative"):
        stage({}, concurrency=4, stall_factor=-1)


def test_a_task_is_restarted_for_slowness_only_once(stage):
    slow = stage.directories[0].name
    plans = {d.name: {"sleep": 0.05} for d in stage.directories}
    plans[slow] = {"sleeps": [30, 30]}
    result = stage(plans, concurrency=4, stall_floor=0.5, timeout=2, retries=0)
    assert [c["task"] for c in calls(stage.root)].count(slow) == 2
    assert "timed out" in result["failed"][0]["problem"]


def test_no_restart_before_three_workers_have_finished(stage):
    names = [d.name for d in stage.directories][:3]
    plans = {name: {"sleep": 0.05 if i < 2 else 1.5} for i, name in enumerate(names)}
    result = stage(plans, concurrency=4, stall_floor=0.5, only=names)
    assert result["restarted"] == [] and result["attempts"] == 3


def test_deep_stages_are_never_restarted_for_slowness(stage, monkeypatch):
    monkeypatch.setitem(tasks.STAGES, "summarize",
                        tasks.Stage("summarize", "vstudio-worker-deep", "note", tasks.RESULT_MARKDOWN))
    slow = stage.directories[0].name
    plans = {d.name: {"sleep": 0.05} for d in stage.directories}
    plans[slow] = {"sleeps": [1.5, 0.05]}
    result = stage(plans, concurrency=4, stall_floor=0.5)
    assert result["restarted"] == []

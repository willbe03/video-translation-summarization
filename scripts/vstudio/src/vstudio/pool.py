"""Run one stage's workers, a fixed number at a time, checking each as it ends.

How a worker starts belongs to the harness, so it comes in as a command
template from the harness file and nothing here knows any harness's flags.
The pool keeps every slot busy: when a worker ends its result is checked at
once, a refused part goes back for another attempt while the others run, and
the next brief takes the free slot. Each attempt is logged for the timing
table, and the worker's own output is kept beside its brief.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable

from vstudio import agents, jobs, pipeline, review, tasks

COMMAND_ENV = "VSTUDIO_WORKER_COMMAND"
DEFAULT_TIMEOUT = 900
# Without a configured concurrency, a long stage still starts no more than this.
DEFAULT_LIMIT = 20
# Stages whose results can be judged one task at a time; the rest only have to
# write something, and their apply judges the set.
TASK_CHECKS: dict[str, Callable[[Path], dict[str, Any]]] = {
    "summarize": pipeline.check_summarize_task,
    "review": review.check_review_task,
}


def problems(checked: dict[str, Any]) -> list[str]:
    found = list(checked.get("problems", []))
    if checked["misformatted"]:
        found.append(f"citations in a form other than (MM:SS): {', '.join(checked['misformatted'][:5])}")
    if checked["holes"]:
        found.append(f"stretches with no citation: {', '.join(checked['holes'])}")
    return found


def command(template: str, brief: Path, *, model: str, effort: str) -> list[str]:
    """The worker's argv: the template's words with the placeholders filled, no shell."""
    try:
        words = shlex.split(template)
    except ValueError as exc:
        raise RuntimeError(f"the worker command does not parse ({exc}): {template}") from None
    if not any("{brief}" in word for word in words):
        raise RuntimeError("the worker command must contain {brief}, where the brief path goes")
    values = {"{brief}": str(brief), "{task}": str(brief.parent), "{model}": model,
              "{effort}": effort, "{worker_prompt}": agents.SYSTEM_PROMPT}

    def fill(word: str) -> str:
        for key, value in values.items():
            word = word.replace(key, value)
        return word

    return [fill(word) for word in words]


def _result(directory: Path) -> Path | None:
    return next((p for p in (directory / tasks.RESULT_MARKDOWN, directory / tasks.RESULT_JSON,
                             directory / tasks.RESULT_TEXT) if p.is_file() and p.stat().st_size), None)


def _refusal(path: Path) -> str:
    """The reason a worker gave for not doing its task, or ""."""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("{"):
        return ""
    try:
        value = json.loads(text)
    except ValueError:
        return ""
    return str(value["error"]) if isinstance(value, dict) and "error" in value else ""


def _stamp(directory: Path) -> tuple | None:
    result = _result(directory)
    if result is None:
        return None
    info = result.stat()
    return result.name, info.st_mtime_ns, info.st_size, info.st_ino


def _passes(directory: Path, check: Callable | None) -> bool:
    result = _result(directory)
    if result is None or _refusal(result):
        return False
    if check is None:
        return True
    try:
        return not problems(check(directory))
    except RuntimeError:
        return False


class _Workers:
    """The running processes, so an interrupt or a timeout can stop a whole tree."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.live: set[subprocess.Popen] = set()
        self.stopped = False

    def run(self, argv: list[str], log: Path, timeout: float) -> tuple[int | None, str]:
        with log.open("w", encoding="utf-8") as out:
            with self.lock:  # nothing starts once the run is being stopped
                if self.stopped:
                    return None, "stopped before it started"
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=subprocess.STDOUT, start_new_session=True)
                self.live.add(process)
            try:
                return process.wait(timeout=timeout), ""
            except subprocess.TimeoutExpired:
                self.kill(process)
                return None, f"timed out after {timeout:.0f}s"
            finally:
                with self.lock:
                    self.live.discard(process)

    @staticmethod
    def kill(process: subprocess.Popen) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def kill_all(self) -> None:
        with self.lock:
            self.stopped = True
            for process in list(self.live):
                self.kill(process)


def _judge(directory: Path, check: Callable | None, before: tuple | None,
           code: int | None, note: str, log: Path) -> tuple[bool, str, int]:
    """(passed, problem, citations normalized) for one finished attempt."""
    result = _result(directory)
    if result is None or _stamp(directory) == before:
        tail = log.read_text(encoding="utf-8", errors="replace")[-300:].strip()
        why = note or (f"exit {code}" if code else "exit 0")
        return False, f"the worker did not write a new result ({why}): {tail}", 0
    if refused := _refusal(result):
        return False, f"the worker refused: {refused}", 0
    if check is None:
        return True, "", 0
    try:
        checked = check(directory)
    except RuntimeError as exc:
        return False, str(exc), 0
    found = problems(checked)
    return not found, "; ".join(found), checked["normalized"]


def run_stage(job: Path, stage: str, *, template: str | None = None,
              concurrency: int | None = None, retries: int = 1,
              timeout: float = DEFAULT_TIMEOUT, only: list[str] | None = None,
              rerun: bool = False) -> dict[str, Any]:
    template = template or os.environ.get(COMMAND_ENV)
    if not template:
        raise RuntimeError(f"no worker command: pass --command or set it once with "
                           f"`vstudio configure --worker-command '...'` ({COMMAND_ENV})")
    directories = tasks.task_dirs(job, stage)
    if only:
        wanted = set(only)
        directories = [d for d in directories if d.name in wanted]
        if missing := wanted - {d.name for d in directories}:
            raise RuntimeError(f"no {stage} task named {', '.join(sorted(missing))}")
    model, effort = agents.tier(agents.tier_of(tasks.STAGES[stage].agent))
    command(template, directories[0] / tasks.BRIEF if directories else Path("brief.md"),
            model=model, effort=effort)  # refuse a bad template before anything runs
    check = TASK_CHECKS.get(stage)
    pending = deque(d for d in directories if rerun or only or not _passes(d, check))
    skipped = len(directories) - len(pending)
    if concurrency is not None and concurrency < 1:
        raise RuntimeError("--concurrency must be at least 1")
    limit = max(1, min(concurrency or DEFAULT_LIMIT, len(pending) or 1))

    workers = _Workers()
    attempts: dict[str, int] = {}
    failed: list[dict[str, str]] = []
    began = time.time()
    total = len(pending)
    def stop(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    # A harness that gives up on a stage sends SIGTERM; the workers sit in their
    # own process groups, so they would outlive vstudio unless stopped here.
    previous = (signal.signal(signal.SIGTERM, stop)
                if threading.current_thread() is threading.main_thread() else None)
    with ThreadPoolExecutor(max_workers=limit) as pool:
        running: dict[Any, tuple[Path, float, Path, tuple | None]] = {}

        def launch(directory: Path) -> None:
            attempts[directory.name] = attempts.get(directory.name, 0) + 1
            log = directory / f"worker-{len(list(directory.glob('worker-*.log'))) + 1}.log"
            argv = command(template, directory / tasks.BRIEF, model=model, effort=effort)
            before = _stamp(directory)
            running[pool.submit(workers.run, argv, log, timeout)] = (
                directory, time.time(), log, before)

        try:
            while pending and len(running) < limit:
                launch(pending.popleft())
            while running:
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    directory, started, log, before = running.pop(future)
                    code, note = future.result()
                    ok, problem, normalized = _judge(directory, check, before, code, note, log)
                    tasks.record_attempt(directory, ok=ok, started=started, exit=code,
                                         normalized=normalized, problem=problem)
                    if not ok and attempts[directory.name] <= retries:
                        pending.appendleft(directory)
                    elif not ok:
                        failed.append({"task": directory.name, "problem": problem, "log": str(log)})
                while pending and len(running) < limit:
                    launch(pending.popleft())
        except BaseException:
            workers.kill_all()
            raise
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)

    seconds = time.time() - began
    retried = sorted(name for name, count in attempts.items() if count > 1)
    jobs.record_timing(job, f"workers-{stage}", seconds, started=round(began, 3), tasks=total,
                       attempts=sum(attempts.values()), concurrency=limit,
                       **({"retried": ",".join(retried)} if retried else {}),
                       **({"failed": len(failed)} if failed else {}))
    return {"stage": stage, "ok": not failed, "tasks": total, "skipped": skipped,
            "attempts": sum(attempts.values()), "concurrency": limit, "retried": retried,
            "failed": failed, "seconds": round(seconds, 3),
            "next": f"vstudio apply-{stage} {job}" if not failed else
                    f"read the logs; rerun with --only {','.join(f['task'] for f in failed)}"}

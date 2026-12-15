# Running workers on Pi

## Contents

- Launching
- The worker command
- Model and effort
- How many at once
- What this harness enforces
- Waiting on a long command

You are in the right file if you are running in Pi, the `pi` coding agent.

## Launching

Pi has no tool that starts a stage of workers and waits for all of them, so
`vstudio run-workers` does it. Each worker is its own non-interactive `pi`
process. The command keeps `--concurrency` of them running, starts the next
brief as soon as one ends, checks each result as it lands, sends a refused or
empty part back once, and logs every attempt for the timing table.

```bash
$VS plan-summarize "$JOB"
$VS run-workers "$JOB" summarize
$VS apply-summarize "$JOB"
```

Do the same for every stage: plan, `run-workers "$JOB" <stage>`, apply. It
exits 0 when every task wrote a result that passes its check. Exit 1 lists the
tasks that did not, each with its problem and the worker's output in
`worker-N.log` beside its brief. Read the problem, then either rerun those
tasks with `--only 003,007` or follow what `apply` says. A rerun without
`--only` runs only the tasks with no result, a refusal, or notes that fail
their check; pass `--only` for a task that `apply` refused.

Only the summary notes are checked one task at a time; for every other stage
the pool checks that a result was written and is not a refusal, and `apply`
judges the set.

On the light and standard tiers, a worker still running at three times the
median time of the ones that already finished in this run, and at least two
minutes, is stopped and started again once. The median waits for three
finished workers. The restart does not use up `--retries`, a task is
restarted for slowness only once, and the output lists it under `restarted`
as well as `retried`.
Deep stages vary too much for this and are left alone. `--stall-factor 0`
turns it off.

## The worker command

The command is set once at install. Put it on one line. Nothing runs it
through a shell, but its words are split the way a shell splits them, so quote
a path with spaces in it:

```bash
uv run --project scripts/vstudio vstudio configure --worker-command 'pi --print --no-session --no-mcp --no-skills --no-prompt-templates --no-context-files --tools read,write --model {model} --thinking {effort} --system-prompt {worker_prompt} {brief}'
```

`{brief}` is the brief path, `{model}` and `{effort}` the tier of the stage,
and `{worker_prompt}` the worker instructions as one argument, which is how
they reach a worker that has no definition file. Do not add `--no-extensions`
when a model you route to comes from an extension, such as a provider that
bridges to another subscription: without extensions that model does not exist.

`--command` on `run-workers` overrides the setting for one stage.

## Model and effort

Both are honoured per worker, because the command passes them. Set the tiers to
Pi model ids, cheap for the light and standard stages and strong for the deep
ones:

```bash
uv run --project scripts/vstudio vstudio configure \
  --tier light=<cheap provider/model>/low \
  --tier standard=<cheap provider/model>/high \
  --tier deep=<strong provider/model>/high
```

On the install this skill is maintained with, the cheap model is the one named
in the `fast` agent definition under `~/.pi/agent/agents` and the strong one
the one in `review-claude`. `vstudio doctor` prints the tiers in force, and
each plan's `model` and `effort` are what its workers will get. The tiers are
global: with Pi ids in them, `install-agents` for another harness would write
those ids into its definitions, so reset them before switching harness.

## How many at once

Pi itself sets no limit, so set `--concurrency 20` at install; without a
setting `run-workers` stops at 20 anyway. The ceiling is the providers' rate
limits: if a stage's workers fail with 429s, run that stage again with a lower
`--concurrency`. A stage with fewer tasks starts them all at once.

## What this harness enforces

`--tools read,write` leaves a worker file read and write and nothing else, so
it cannot run a command: the exec ban is real here, as with Claude Code's
definitions. `--no-context-files` and `--no-skills` keep the machine's
instructions and this skill out of the worker, and `--no-session` leaves no
transcript behind. Extensions still load, so a permission gate the user runs
applies to workers as well.

## Waiting on a long command

`asr` and `run-workers` can take many minutes. Run them in the foreground with
the bash tool's timeout above `--timeout` times `--retries` plus one, which
is 1800 seconds by default, plus a minute. If your Pi has background task
tools, start the command there and wait on it instead. A process started with
`&` or `nohup` is invisible to you: nothing will tell you it finished. If the
command is stopped, it stops its workers too.

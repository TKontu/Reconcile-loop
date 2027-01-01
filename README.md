# Reconcile-loop

A workflow for running coding agents on a project in short rounds. In each round a planner agent picks
small tasks, separate agents implement them on their own branches, the PRs are reviewed and merged,
and the backlog is updated to match what was actually merged. The next round starts in a new session
that reads the repository, not earlier chats.

![The reconcile loop: takeoff, plan-round, parallel execute-task lanes, review-round, merge-round, reconcile, handoff, then /clear and repeat](loop.png)

Agents forget between sessions and tend to report their own work as done. Here progress lives in files
in the repo, and a task only counts once it has been reviewed, merged and recorded in the backlog.

It runs on four projects in Rust/CUDA and Python, with about 6,700 merged PRs so far. The
[field notes](docs/field-notes.md) give the figures and the failures that shaped the design.

## What you need

- Git and Python 3.11+.
- A coding agent: Claude Code, Codex, or any agent that can follow a Markdown prompt.
- In your project: a document describing what you are building, a backlog of tasks (plain Markdown
  is fine) and a command that checks your work, such as your test suite.

## Quickstart

From the root of a clean checkout of your project:

```sh
curl -fsSL https://raw.githubusercontent.com/TKontu/Reconcile-loop/main/scripts/install.py | python3 - . --all
```

The installer fetches the pack (add `--ref vX.Y.Z` to pin a release) and copies the core files. `--all`
adds every optional part; pick `--claude`, `--codex` or `--supervisor` instead to
take only some. It never overwrites a file you already have: the pack's version goes beside it as
`*.pack-new` for you to merge. `.agent/pack.lock` records what was installed, so running the same
command again updates unmodified files and leaves your edits alone. To read the script before
running it, clone the repository and run `python3 path/to/Reconcile-loop/scripts/install.py . --all`.
Copying the folders by hand works too. Running several projects? Add `--shim` when installing from a
clean clone: the supervisor and merge-guard scripts become small shims that run that clone's copy,
so the projects share one version instead of drifting into forks.

Review and commit what it added, then open your agent in the project and run bootstrap:

- Claude Code: `/bootstrap`
- Codex: `$bootstrap`
- Other agents: "Follow `.agent/commands/bootstrap.md`"

Bootstrap writes `.agent/config.toml` with your real paths and check command, adds the workflow rules
to your `AGENTS.md`, ignores `.agent-runs/` and gets one task ready. It does not start any work.

## Run a round

| Step | Who | What happens |
| --- | --- | --- |
| [takeoff](.agent/commands/takeoff.md) | Planner, new session | Reads the repo and reports where things stand |
| [plan-round](.agent/commands/plan-round.md) | Planner | Picks tasks and writes one assignment file per task |
| [execute-task](.agent/commands/execute-task.md) | One agent per task, own checkout | Implements, runs checks, opens a PR, returns a result file |
| [review-round](.agent/commands/review-round.md) | Planner and a reviewer | Checks each PR against its assignment |
| [merge-round](.agent/commands/merge-round.md) | Whoever may merge, usually you | Merges approved PRs |
| [reconcile](.agent/commands/reconcile.md) | Planner | Updates the backlog to match what merged and closes the round |
| [handoff](.agent/commands/handoff.md) | Planner | Writes a short note for the next session |

Start each step the same way as bootstrap (`/takeoff`, `$takeoff`, or point the agent at the file).
You carry files between agents: give each implementing agent its assignment from `.agent-runs/`, then
record the result it returns with `python3 scripts/round.py record`. The script only keeps the round
records consistent. It does not start agents, run tests or merge. The [worked example](examples/one-round.md)
shows a full round with commands.

Optional helpers: [status](.agent/commands/status.md) reports on the backlog without changing anything,
and [pr-verdict](.agent/commands/pr-verdict.md) gives an advisory review of one PR.
[`scripts/merge_guard.py`](scripts/merge_guard.py), part of the core, is the default merge path: from
round 1 the planner merges reviewed PRs through it, only at the reviewed head, and it leaves
`.agent/config.toml`, `.claude/*` and itself to the operator; deny raw `gh pr merge` in your agent
settings so it stays the only merge path. Claude Code also
gets three subagents (review-lens, ci-watcher, quick-fixer), whose Codex skills read the same files
under `.claude/agents/`, so copy that folder for Codex too, and `fable-consult`, a deliberate
one-question consultation that nothing in the workflow starts.

## Run rounds unattended (optional)

[`scripts/round_supervisor.py`](.agent/supervisor.md) drives the same steps without you: from a
Herdr pane it starts a fresh Claude Code session per round, waits for a validated handoff, then
starts the next. A watchdog nudges or replaces a stuck round, turns repeated failure into a diagnosing round, and never approves a dialog; see its "Running unattended" checklist.
`python3 scripts/round_supervisor.py up --for 8h` opens the loop and a dashboard;
`/loop-manager` (`$loop-manager` in Codex) takes over watching it from another session, and
`/manager-handoff` hands that job on.
[`scripts/lanes.py`](.agent/supervisor.md#live-work) starts long work in lanes that outlive a
round, reports which have finished or died, and releases finished lanes' tabs and worktrees by rule.
[`scripts/loop_models.py`](.agent/supervisor.md#models) holds one table of models per role: the
supervisor and the lanes refuse to start on a model it does not list, or on none.
An explicit [model change request](.agent/commands/loop-manager.md#changing-model-defaults)
lets the manager prepare a reviewed update to `.agent/models.toml` for normal integration.
The planner can merge it under the usual project policy while project settings remain protected.
Nothing else depends on these three; leave them out to keep driving rounds by hand.

## Companion tools

Two separate tools from the same setup, each optional:

- [gpuqueue](https://github.com/TKontu/gpuqueue): leases, a fair queue and a dashboard for one
  machine's GPUs, local models and CPU, shared by many projects and agents at once. Parallel lanes
  reserve compute there instead of assuming it is free.
- [reviewserver](https://github.com/TKontu/reviewserver): one hub for every project's review pages,
  each at its own hostname. People review documents, labels and results in the browser, and agents
  read the answers back with `review answers`.

## Reference

- [SPEC.md](SPEC.md): the full rules.
- [.agent/commands/](.agent/commands/bootstrap.md): instructions for each step.
- [templates/](templates/assignment.md): assignment, result, task and handoff templates.
- `python3 scripts/round.py --help`: the round script.
- [.agent/supervisor.md](.agent/supervisor.md): the optional unattended loop.

## Contributing

Run `python3 -m unittest discover -s tests` and `git diff --check`. The tests need no network or extra
packages. Only `main` is maintained; an older, larger version is kept on the
[docs/standalone-patterns](https://github.com/TKontu/Reconcile-loop/tree/docs/standalone-patterns) branch.

MIT licensed ([LICENSE](LICENSE)). Keep the notice when you copy the files.

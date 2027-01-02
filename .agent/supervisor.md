# Optional round supervisor

`scripts/round_supervisor.py` runs the loop unattended: one fresh planner session per round,
started and watched inside the Herdr terminal multiplexer. It is an add-on. The protocol, the phase
procedures and `scripts/round.py` never depend on it; delete the script and the loop still runs by
hand. The supervisor itself is a plain process with no LLM; the only model is the per-round
orchestrator it starts.

Requirements: a POSIX system, Python 3.11+, `herdr`, a supported planner CLI (`claude`, `agy` or
`codex`) and an authenticated `gh`, with the
project bootstrapped (`.agent/config.toml` present with a model table, see [Models](#models);
`.agent-runs/` ignored). Commands run from a
Herdr pane (`HERDR_ENV=1`) in the project root.

## How a round turns over

1. The supervisor opens tab `round-planner-<repo>`, starts the configured planner (`claude` by
   default, or `--planner agy|codex` / `[supervisor] planner`) as Herdr
   agent `round-planner-<repo>`, and submits the round prompt: takeoff, then one full round.
   `opencode` runs lanes only: its interactive command does not document `-m` and accepts unknown
   options silently, so a planner's model pin could be dropped unseen.
2. The orchestrator's last action is `round_supervisor.py complete --outcome continue`. It refuses
   unless `HANDOFF.md` was written this round, passes `python3 scripts/round.py check-handoff` and
   ends with one `## Main path` line (below).
   Herdr's `idle` is never taken as completion, because an orchestrator waiting on CI is idle too.
3. The supervisor sends `/exit`, closes only the tab it created, waits `gap_s`, and starts the next
   round. A new process replaces `/clear`, so the fresh context holds by construction.
   A round that ended with `--wake-on PATH` is followed by a wait instead (below).

## The main path

`HANDOFF.md` names the project's critical path in one line under `## Main path`:

    <item>: running | blocked on <one cause> | owner: planner|manager|operator | since round N

`complete` refuses a handoff without it, puts it in the round's news line and keeps it in
`main_path.json`; the same blocker standing two rounds raises one desktop notification. When the
main path is blocked a round picks lanes in a fixed order and stops there: remove the blocker
(diagnose, fix, preempt a resource, decide as recommended), prepare the next main-path steps
offline, then other ready backlog items. It never invents work to fill a round: with nothing that
qualifies it runs no lanes and waits.

## Waiting on an event (`--wake-on`)

A round whose main path is running in a lane, or that has nothing qualifying to do, ends with
`complete --outcome continue --wake-on PATH [--wake-after 90m]`. The supervisor then starts the
next round when the first of these happens: `PATH` exists (for example the lane's `runner.rc`, or a
flag a small watcher writes once a service is back), a ruling the planner has not seen arrives, an
owed item is closed, or the time limit passes. Such a round is a chosen wait, so it is not counted
toward the "default branch unchanged" breaker. The stop controls are obeyed during the wait, and a
supervisor restarted during it resumes the wait instead of starting a round. `--wake-on` also works
with `--outcome wait`, where it ends the cause wait early.

## Rulings

A ruling is the operator's (or their loop manager's) decision for the loop:
`python3 $S note --kind ruling --ref REF --text "..."`. The planner's next `note` call of any other
kind prints every ruling it has not seen, once; the round carries out a ruling that stops, starts
or re-orders work in the same round and records it at reconcile. A ruling wakes a waiting loop. An
`open` item needs `--default "<what the loop does if unanswered>"`, the loop carries on with that
default unless the step is irreversible, and an `open` on a ref that already has a ruling is
refused.

## Live work

Long work runs as Herdr lanes in their own `live-<repo>-<lane>` tabs, opened in the supervisor's
workspace. Lanes never create Herdr workspaces. The supervisor never touches them.
The round carries such a lane in `HANDOFF.md` instead of waiting, and the next takeoff finds it
there and in `.agent-runs/`. Anything long must be a Herdr lane, because the orchestrator's own
subagents and background commands end with its session.

`scripts/lanes.py` gives lanes a lifecycle the round prompt follows. It needs no LLM, and the
supervisor only reads its records for the dashboard.

```sh
L=scripts/lanes.py
python3 $L start sweep --cwd ../proj-lanes/sweep --cmd run_sweep.sh   # or --agent claude|codex|agy
                             # [--result out/lane-result.json]: done once written
python3 $L status            # running, done, recorded, blocked, dead (with its resume command), unknown
python3 $L recorded sweep --note "round 12, PR #40"
python3 $L cleanup           # dry run; --go acts
```

- `start` opens the tab in `$HERDR_WORKSPACE_ID` and refuses a name already in Herdr or a lane
  that is still running. A `--cmd` lane runs under a wrapper that writes `runner.pid`,
  `runner.log` and `runner.rc` (exit code and time) under `.agent-runs/lanes/<lane>/`, next to the
  `lane.json` record. Outside Herdr a `--cmd` lane is detached with `setsid -f nohup`.
- `status` never reads Herdr's `idle` as finished: an idle agent lane stays `running` until its
  result and PR are checked and it is marked `recorded`. A recycled pid reads as gone. A lane
  started with `--result FILE` reads `done` once that file exists and is not empty, even if its
  driver never exits, so a finished lane does not keep rounds waiting. A `--cmd` lane that exits 0
  with a usage-limit notice near the end of `runner.log` reads `blocked`, not `done`: agy exits 0
  when its quota is out.
- `lanes.py worktree <lane> --branch <branch> [--from <ref>]` creates a lane worktree and prints its
  path. When the checkout sits on a network file system (NFS, CIFS, 9p, sshfs, Ceph, Gluster) the
  worktree goes to `~/lanes/<slug>/<lane>` on local disk (unless the home directory is itself on a
  network share); otherwise beside the checkout as
  `<repo>-<lane>`. `[supervisor] lane_root` overrides both (`"sibling"` keeps the old place). On
  the dev server, with `/work` on an NFS share of hard disks, a fresh particlesimulation checkout
  took 82 s locally against 1391 s on `/work`, a cold `cargo test --no-run` 64 to 97 s against 405
  to 516 s, and `git status` 0.2 to 0.4 s against 2.2 s. The objects stay in the main checkout's
  `.git`, so branches and PRs work as before. Copy anything a review page or another project reads
  (the review hub serves only `/work`) under the main checkout.
- `cleanup --go` runs after `/merge-round` and before `/handoff`. It closes a lane tab only when
  every pane in it is settled, the lane is not carried in `HANDOFF.md`, its record (if any) is
  `done` or `recorded`, and its worktree is finished or gone. A tab carried by name protects its
  worktree as well. It then removes, with plain `git worktree remove`, each lane worktree (a
  sibling `<repo>-...` path, a path under the lane root or a recorded lane cwd) whose newest PR is merged or closed and none is
  open. It holds and reports anything carried, dirty, unpushed, busy, without a PR or still live,
  and a tree holding non-empty ignored data (`raw-store`), which `git worktree remove` would
  delete; the hold names the path and its size, so it can be moved out before the next sweep.
  Cargo's `target/` beside a `Cargo.toml`, `node_modules` and tool caches are build output, not
  data, and never hold a tree. A finished lane that ran outside every worktree (a gate or data
  dir, all its panes in the record's cwd) has its tab closed. Untracked launchers (`run.sh`, `run2.sh`,
  `*_runner.sh`), caches and main-checkout copies (`.env`, `HANDOFF.md`) are deleted
  first and never count as dirty, so a lane's `.env` must stay a copy: keep lane-specific settings
  in the lane's launcher or record, never only in that file. A `recorded` lane is released even when HANDOFF.md still carries
  it, and its detached or PR-less tree once nothing in it is uncommitted or unpushed.
- The supervisor checks lane records every fingerprint interval. A lane HANDOFF.md carries that
  reads `dead` gets one dashboard `issue` per episode; it is not relaunched by the supervisor.
  Protected tabs (planner, loop, supervisor, manager, review server), other repos' tabs and tabs
  outside the lane paths are never closed. The round carries every held lane with its reason.

## The no-endless-wait bound

| Trigger | Default | Response |
|---|---|---|
| Transcript silent (subagents included) | 45 min | Nudge |
| No change in default branch, PR heads or round ledgers | 3 h | Nudge |
| Approval dialog unanswered | 30 min | Notify, refuse with Esc, tell the agent. Never approves |
| Usage-limit notice on screen (Claude Code or agy wording) | until the reset time it names plus 5 min; 6 h when it names none | Switch planners. If all are limited, wait and retry. No nudge spent; at most 3 such prompts without outward progress |
| 3 nudges with no outward progress | | Recycle: new session; takeoff rebuilds from Git |
| 3 nudges in a row that Herdr could not deliver | | Recycle, named as such; an undelivered nudge does not count as silence |
| Round older than, not counting time waited on a usage limit | 12 h | Recycle |
| 2 consecutive recycles, or the default branch unchanged over 3 rounds | | Diagnosing round (below) |
| A planner's `complete --outcome halt` | | Diagnosing round (below) |
| A planner's `complete --outcome wait --cause C [--until T]` | up to 12 h | Wait until T, then diagnose again |
| A planner's `complete --outcome continue --wake-on P` | 90 min (`--wake-after`) | Next round when P exists, a ruling arrives, an owed item closes, or time is up; not counted as no-advance |
| A planner's `complete --outcome wait --cause goal-blocked` (`[goal]` repos) | no limit | Goal wait: next round when a goal row this repo owns changes state or detail, the goal file changes, a ruling arrives or an owed item closes; a success, never a cause or no-advance |
| The same cause unresolved twice in a row (a planner's halt or wait cause, or the breaker's own `no-advance`/`recycled` when a diagnosing round left the default branch unmoved) | | HALT and notify, naming the cause |
| Operator `stop` or `stop-after-round` | | HALT. `stop` and `halt-all` also tell the manager and the live round at once (below) |

**Diagnosing rounds.** A loop that makes no progress is fixed by reconciliation, not by retry or a
bare halt. When the breaker trips or a planner asks to halt, the next round's prompt starts with a
diagnosing preamble: reconcile the failed or empty rounds; classify the cause with evidence
(`executor-limit`, `backlog-exhausted`, `blocked-on-operator`, `tool-broken`, `lanes-failing` or
`other`); act on it (switch harness, re-rank or split items, repair a tool, turn a block into a
precise owed item); then plan whatever that unlocks. Only when an external event alone can unblock
every lane does the round end with `wait`, naming the cause and, if known, when it clears (ISO
time; capped at `wait_max_s`). The stop controls are obeyed during a wait. A halt or wait without
`--cause` is refused; a missing cause in a sentinel counts as `unspecified`. A wait whose `until`
is still in the future is pending, not unresolved, so a multi-day limit waits in `wait_max_s`
steps without halting; once its time has passed the same cause escalates. Only an advance of the
default branch resets the cause count; a round ending `continue` without moving it does not. The diagnosing state is held in memory, so a supervisor
restarted mid-diagnosis forgets the previous cause.

**Planner usage limits.** When the planner shows a quota notice, the supervisor retires that
session and resumes the same round on the next available planner. It keeps the original base and
breaker counters. The replacement checks the ledger, rulings, lanes and PRs before continuing.
Running lanes stay in place. The preferred planner returns at a round boundary after reset.

The configured or command-line planner comes first. The alternatives are Codex, Claude and agy, in
that order, skipping unavailable CLIs and providers without a planner model in the effective table.
Only the preferred CLI receives its extra flags and configured effort. Fallbacks use their own
role defaults. If a replacement disappears within two polls, try the next planner in the same round.
A single-provider profile stays on that
provider. The prompt skips exhausted providers for new lanes, using other authorized increment
models if the preferred executor list is exhausted.

Availability follows observed notices, without polling subscription APIs. The supervisor saves
per-project reset times in `.agent-runs/supervisor/planner-limits.json` across restarts. Named
resets include a five-minute margin. A time without a zone is local. Missing or implausibly distant
resets (over eight days) use `limit_max_s` (six hours). If all planners are limited, the supervisor
waits until one recovers. Quota interruptions do not count as failed rounds.

Only outward progress refunds nudges, so a session that merely keeps its transcript busy cannot
extend a round forever. `run --set KEY=SECONDS` shortens any timer for a trial.

## Configuration

The supervisor reads `.agent/config.toml`: `[project] default_branch` (default `main`) and an
optional `[supervisor] permission_mode` (default `auto`). Unattended sessions cannot answer
approval dialogs. Planners and `lanes.py start --agent` lanes start with the same flags from one
table (`UNATTENDED` in `scripts/loop_models.py`): Claude `--permission-mode <mode>`, Codex
`--approve-for-me`, agy `--mode auto --dangerously-skip-permissions`, opencode `--auto`. An agy
review lane (`loop_models.py run agy --role review`, or `lanes.py start --agent agy --role review`) is the exception: it starts in `accept-edits`
mode with a command allow list (read, build, test, `gq`; `REVIEW_ALLOW` plus
`[supervisor] review_allow`) and denials for writes to GitHub and branch moves, never with
`--dangerously-skip-permissions`, which a Claude planner's auto mode refuses to launch. agy
matches rules as command-line prefixes, so the list guards against mistakes, not a determined
agent (`python3` or a chained command runs anything), and accept-edits still lets it edit files in
its checkout (start it in a detached review worktree); the token and keys a lane holds are the hard
limit. Claude's
auto mode still asks after 3 blocked actions in a row or 20 in total, and for protected paths such
as `.claude/`; the watchdog refuses a dialog left open for 5 minutes (`blocked_s`) and tells the
planner to do it another way. Print-mode Claude lanes add `--permission-prompts none`, so nothing
waits on a prompt. With `[supervisor] usage_url` (or `GQ_URL`, gpuqueue's address) set, the
supervisor posts one row per round to that cloud-usage ledger: the planner's harness, model and
tokens (Claude and Codex transcripts; agy and opencode keep no readable count). Lanes are not
counted, and no cost is computed: subscription seats have no per-token price.
Optional `[supervisor] lane_harnesses` lists executor harnesses in order of preference, with
launch templates in `[supervisor.harness_commands]` (see `.agent/config.example.toml`). When it is
set, the round prompt tells the planner to start each lane with the first available harness, to
move to the next when one hits a usage limit or is refused (never to wait or halt over it), to
record the harness per lane in `HANDOFF.md`, and to open lane tabs with `--cwd <lane worktree>`.
Without the key the prompt is unchanged. Merges still follow `[policy] merge_authority`: when it is not the planner's, approved PRs are
parked in `HANDOFF.md` and on the dashboard as owed to the operator. `--claude-arg` adds flags to
every session; a `--model` among them is checked against the table like `--planner-model`.

Herdr agent names are global across projects, so every name the supervisor uses carries the repo
slug: `[supervisor] name` if set, else the checkout's directory name (lowercased, non-alphanumerics
as `-`). Several repos can then run loops side by side. Two checkouts with the same directory name
need distinct `[supervisor] name` values; `run --dry-run` and `status` print the names, and the
supervisor refuses to adopt a planner agent whose working directory is another checkout. Tabs are
created with `--workspace "$HERDR_WORKSPACE_ID"` (the supervisor's own workspace), never the
focused one, and `run` refuses without that variable. `ROUND_SUPERVISOR_ROOT` points the supervisor at another checkout.

## Goal rows (optional)

A repo that serves a shared, executable goal (rows with one owner repository and one check each)
opts in with a `[goal]` section in `.agent/config.toml`: `repo`, its owner id in the rows, and
`status`, a JSON file of rows (`{"rows": {id: {"state", "owner", "detail"}}}`, path relative to
the repo or absolute), or `command`, an argv that prints that JSON (it runs at every poll of a
goal wait, so it must be quick and read-only). Optional `file` names the goal definition. Then:

- The round prompt's third lane choice, "other ready backlog items", becomes "a red goal row this
  repo owns, or a repair of an in-flight assignment", and lists the red rows. `round.py assign`
  needs `--row ID` (refused unless the row is red and owned by `repo`) or `--repair ASSIGNMENT` (an
  assignment of this round that is not merged or cancelled).
- With neither, the round ends `complete --outcome wait --cause goal-blocked`: no new session
  starts until one of this repo's rows changes state or detail, the goal file changes, a ruling
  arrives or an owed item closes. It counts as success, not as no progress, and resets the
  no-advance count. `complete` refuses it while this repo owns a red row (assign `--row` instead).
- Fix cap: `round.py record` refuses a third repair result for an assignment (every result after
  its first, plus its repair assignments' results) unless `--ruling REF` names the ruling. A
  repair of a repair is recorded against the original assignment and counts there.
- `note --kind open` also needs `--class epistemic|critical|goal`; anything else is decided as
  recommended and recorded with `--kind decision`.

Without `[goal]` none of this applies, and `goal-blocked` is an ordinary wait cause.

## Running unattended

The watchdog never approves a dialog, so every action a round needs must already be allowed.
Check each item before a long `up`:

1. **Merge delegation.** The example `[policy] merge_authority` in `.agent/config.example.toml`
   lets the planner merge through `scripts/merge_guard.py` from round 1; deny raw `gh pr merge` in
   your agent settings. The guard leaves `.agent/config.toml`, `.claude/*` and itself to you, plus
   any `[merge_guard] operator_paths` (default `[]`). To keep merges with the operator instead,
   use the commented alternative; approved PRs are then parked as owed.
2. **Allow rules.** Add the commands rounds and lanes run to your local agent settings yourself;
   [`templates/settings.local.example.json`](../templates/settings.local.example.json) is an
   example to merge into `.claude/settings.local.json`. Agents cannot add permission rules for
   themselves, and must not be asked to. The installer's Claude component adds to the tracked
   `.claude/settings.json` the rules for actions the pack already delegates, so they never reach
   the operator as questions: `python3 scripts/merge_guard.py` and `python3 scripts/push_branch.py`,
   which pushes only the current `task/`, `reconcile/` or `records/` branch to its namesake on
   origin, takes no refspec and never forces. Raw `git push` gets no allow rule (Claude matches
   rules as prefixes, so a pattern would also pass `task/x:main`); force pushes and raw
   `gh pr merge` are denied. A rule you delete stays deleted (`.agent/pack.lock` remembers it), and the
   change is yours to merge, since the guard leaves `.claude/*` to you. agy and Codex sessions start
   approval-free (`UNATTENDED`) and have no per-project allow list here to write. `herdr pane run:*` is broad: it types any command into
   any pane, so allow it only where that is acceptable, or narrow it.
3. **Harnesses.** List the executor harnesses you have in `[supervisor] lane_harnesses`, each
   with a non-interactive launch template, so a usage limit on one moves lanes to the next.
   Codex's `-s workspace-write` sandbox needs unprivileged user namespaces (bwrap) and fails on
   hosts that block them; there use its approval-free mode (`--approve-for-me` in the example)
   inside the lane worktree instead.
4. **Lane release.** Rounds run `scripts/lanes.py cleanup --go`, and the supervisor runs it again
   between rounds (only removals are logged), so a skipped cleanup leaves no worktrees behind. It
   closes a finished lane's idle tabs before removing its worktree, so the tab's shell does not pin
   the tree, and holds tabs outside a registered lane worktree. Nothing else to configure.
5. **Stop controls.** Use `up --for <duration>` or `stop-after-round`; a halt names its cause in
   `HALT` and on the dashboard. Expect a halt when the same cause survives two diagnosing rounds:
   a round that ends `continue` without advancing the default branch does not reset the count.

## Models

Every launch names a model. By default the table lives in `.agent/config.toml`. For
[operator-directed changes](commands/loop-manager.md#changing-model-defaults), a tracked
`.agent/models.toml` replaces the active harnesses, role lists, planner (including any
`planner_model` pin), effort and lane order. Removing it restores the original defaults.
The model table grants access. The manager and planner fields choose their preferred harness,
and `lane_harnesses` orders executor preferences. Keep alternate roles in the table when changing
a preference. Omitting a harness excludes it even after a quota reset. See the
[manager rules for temporary and exclusive requests](commands/loop-manager.md#changing-model-defaults).

For a project authorized to use all three harnesses, this example prefers Claude, with Codex
then agy on planner quota. A Claude builder normally gets a Codex reviewer even while Claude
has capacity. An explicit role table can replace a harness's `"default"` entry.

```toml
[supervisor]
manager = "claude"
planner = "claude"
planner_effort = "medium"
lane_harnesses = ["claude", "codex", "agy"]

[supervisor.models]
claude = "default"
codex = "default"
agy = "default"
```

| Harness | Manager and planner | Execution and fixes | Watch | Review |
|---|---|---|---|---|
| agy | Neon medium | Neon medium | Helium low | Neon medium |
| Codex | Astra 6.3 low | Sol 6.2 high | Sol 6.2 low | Astra 6.3 |
| Claude | Opus 5.5 | Opus 5.5 | Haiku 5.5 | Opus 5.5 |

`show` prints exact IDs. An explicit planner effort overrides the preferred planner's default.
For portable headless work, run one task from its assigned checkout. For example,

```sh
python3 scripts/loop_models.py dispatch increment "Implement the assigned change"
python3 scripts/loop_models.py dispatch review --builder codex "Review the pinned head"
python3 scripts/loop_models.py dispatch watch "Check the required CI jobs"
python3 scripts/loop_models.py dispatch advice --prefer claude "Assess this design tradeoff"
```

Dispatch skips unavailable CLIs and known planner limits. It tries each eligible harness once
on a terminal quota notice, including a zero exit from agy. It preserves the checkout, asks the
replacement to inspect partial work, and writes the actual harness to stderr. Keep irreversible
actions outside retryable tasks. Other failures return directly. Use `run` for explicitly pinned
commands with native flags. Interactive agent lanes stay with their owner for handoff.

For one deliberate consultation, use only a model authorized for the project. On agy use
`gemini-4-carbon-high` in plan mode only for keystone design or judgment bottlenecks.
On Codex use `dispatch advice --prefer codex` for Astra at high effort. On Claude call the named Fable agent
with `Agent(subagent_type="fable-consult", effort="high")`. Give the qualifying reason and one
bounded question. Record the reason in one line and use authorized Opus if Fable is at quota.
Keep Fable out of scheduled work. Ordinary `dispatch advice` uses an authorized planner at
high effort. New manager launches skip known planner limits.
A running interactive manager keeps its session and any unsent input.

Specify a planner and at least one lane harness. Give each builder an increment model. The first
ID in each list is the default. Claude, agy and Codex support interactive roles. OpenCode supports
lanes (`provider/model#variant`). Consultation settings, permissions and launch commands stay in
the protected config. Invalid model files block launches.

Set `manager` under `[supervisor]` to select its harness and under that harness's model table to
override its planner model. `python3 scripts/loop_models.py manager` prints the choice. Add
`--launch` to open a pinned interactive session, then invoke the loop-manager helper there.

| Role | Used for |
|---|---|
| `manager` | interactive loop manager, defaults to the planner |
| `planner` | the round's orchestrator, every round including diagnosing ones |
| `increment` | executor lanes and fixes |
| `review` | independent reviews, defaults to increment |
| `watch` | CI polling, lookups, small chores |
| `consult` | One qualifying advisory question. Never schedule a consultation or use one for a round, lane or review. |

- **At launch.** `round_supervisor.py run`, `up` and `run --dry-run` refuse, before anything starts,
  a config that is missing, unreadable or without this table, and a planner model the table does
  not list. The refusal names the file and the reason; `run` and `up` also post it once a round as
  an `issue` in the news, since nobody may be watching that terminal. `lanes.py start` refuses a
  harness, role or model the table does not list; without a table it refuses an unnamed model. A
  restarted supervisor that adopts a live round keeps that round's kind (diagnosing or not) and
  the breaker's counters. `scripts/loop_models.py run <harness> --role <role> -- <flags>` starts a
  headless CLI pinned to the role; a `--cmd` lane's launcher should start its agent that way, since
  the launcher itself is not read.
- **Inside Claude sessions.** `lanes.py --agent claude` and `loop_models.py run claude` pass
  `availableModels` and a denial of the `fable-consult` agent through `--settings`, so a lane and its
  subagents cannot select the consult model. The planner can start `fable-consult`, and nothing else
  on that model: it is denied as an Agent parameter. A hand-written `claude -p --model X`
  does not get this; the tracked settings below still apply to it.
- **Tracked `.claude/settings.json`.** Set `model` to the planner's model and deny
  `Agent(model:fable)` and `Agent(model:claude-fable*)`. This covers the manager's session and every
  lane worktree. The `fable-consult` agent pins its own model, so it stays available to the manager and the planner.
- **After each round.** The supervisor reads the transcripts of the planner, its subagents and the
  lane worktrees since the last check and posts one `issue` naming any model outside the table.
  The planner's own transcript is labelled `planner` and its subagents `planner subagent`; an
  Agent call that names no model runs on its parent's. The planner's own `fable-consult` calls are
  not reported.
  `scripts/loop_models.py audit --hours 24` does the same by hand for lanes.

Limits: codex, agy and opencode have no allow-list here, so a session of theirs could still switch
model; the audit reads Claude and Codex transcripts only, and of a planner only a Claude one. It
covers lanes whose worktree was already removed if a poll (every `fingerprint_s`) saw them. A
running supervisor keeps its old settings until it is restarted.

## Operating it

State lives in `.agent-runs/supervisor/` (`supervisor.log`, `news.jsonl`, `current.json`,
`complete.json`, `HALT`).

```sh
S=scripts/round_supervisor.py
python3 $S run --dry-run          # policy and preconditions; starts nothing
python3 $S up --for 8h            # tab round-loop-<repo>: supervisor on top, dashboard below
python3 $S status
python3 $S stop-after-round       # the normal stop
python3 $S stop-in 2h
python3 $S stop                   # halt at the next poll; the orchestrator keeps its tab
python3 $S clear-halt             # also clears stop flags and any deadline
```

The dashboard shows state, time limit, lanes, items owed by the operator and a scrollable news feed
(`j`/`k`); `s` toggles stop-after-round and `q` closes only the view. It refreshes every 3 s
while the loop moves, every 15 s after a quiet minute and every 60 s after ten; while halted it does
not poll at all and redraws on a key. The orchestrator fills the feed
with `note` (at most 140 characters). The supervisor adds `health` entries, at most one of each
kind an hour: three tick errors within 15 minutes, which would otherwise only reach
`supervisor.log`, and supervisor code on disk that differs from the running copy (an update, or a
`--shim` clone moved on), a reminder to `stop-after-round` and `up` again. Once a day it also
reports lane worktrees that cleanup has held for over 24 hours for a reason that waits on someone
(raw data to move, uncommitted or unpushed work, no PR). Herdr names are at most 32 characters, so
a slug longer than 18 is cut and given a 4-hex hash tail. A restarted supervisor adopts the open round rather than
starting another. `run` refuses if another Claude session is working in the checkout
(`--allow-other` overrides), if `HALT` exists, or if another supervisor holds the lock. The
operator's loop-manager session does not count: the pane that ran `manager take`, or a Herdr agent
named `loop-manager-<repo>` (or listed in `[supervisor] manager_names`). A terminal title is not
matched, so a planner that once ran the loop-manager command still counts.

To watch the loop from a separate session, use the [loop-manager](commands/loop-manager.md) helper.
At round boundaries the supervisor also prompts the manager when the loaded scripts change on
disk or a shared clone's revision differs from the installed pack lock. It retries failed delivery
at a later boundary. The notice itself never installs files or restarts the loop.
One session manages a loop at a time: `round_supervisor.py manager take` makes the calling pane the
manager (`.agent-runs/loop-manager/owner.json`) and tells the previous one, Claude or agy, to run
[manager-handoff](commands/manager-handoff.md) and stop. The supervisor prompts the recorded
manager's pane when a round completes, the loop halts, a round opens an `open` item, or `run` exits
without a halt, so the manager needs no timer or recurring check. `manager check` starts the
handling of each prompt and exits non-zero once the session was replaced. Steering commands (`up`, `run`, `stop`,
`stop-after-round`, `stop-in`, `clear-halt`, `note`, `halt-all`) are refused from a replaced
manager's pane while an agent still runs there. A supervisor restarted during a timed wait between
rounds resumes that wait (`wait.json`), and round numbers continue from `current.json`.

## First run

Check each step before the next: `--dry-run` finds the transcript directory and a working
fingerprint; one `up` round reaches `complete` only after a valid handoff; turnover closes only the
planner tab and leaves a dummy `live-<repo>-*` lane alone; the next round's takeoff lists that lane
and `lanes.py status` reports it; `lanes.py cleanup` holds it while carried and releases it once
finished; a
killed and restarted supervisor adopts the round; then two real rounds and `stop-after-round`.
A stop leaves `HALT`; run `clear-halt` before the next `up`. To pause every project at once,
`python3 scripts/round_supervisor.py halt-all` does `stop` in each live supervisor under `--root`
(default: the directory holding this checkout); `--after-round` lets current rounds finish. Each
then needs its own `clear-halt`. An operator halt means halt: `stop` and `halt-all` prompt each
loop's manager ("operator halt: do not clear it, do not restart, start lanes or merge") and, unless
`--after-round`, tell the round in progress to stop after its current command. Only the operator
clears an operator halt.

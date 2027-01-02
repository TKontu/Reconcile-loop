#!/usr/bin/env python3
"""Run the plan/execute/review/merge/reconcile/handoff loop, a fresh planner session each round.

Optional add-on: the core workflow never depends on it. Needs POSIX, Herdr, a planner CLI and an
authenticated `gh`. See .agent/supervisor.md.

A plain process (no LLM) in its own Herdr pane. Each round gets a new planner process with a
supervisor-chosen session id, so "cleared" holds by construction. Completion is an explicit,
validated sentinel, never Herdr's ``idle``: an orchestrator waiting on CI is idle too.

Live lanes carry over untouched: they run in their own ``live-<repo>-<lane>`` Herdr tabs, and the only tab
this process ever closes is the one it created for the round's orchestrator.

Watchdog: transcript silence or no outward progress (main, PR heads, round manifests) earns a
nudge; only outward progress refunds nudges, so a heartbeat that merely keeps the transcript
growing cannot wait forever. Exhausted nudges recycle the session. A planner at quota hands the same
round to an available authorized planner, or waits for a reset if none is available; a nudge that Herdr
could not deliver is not counted as silence. Repeated recycles, a frozen
default branch or a planner's halt start a diagnosing round; only the same cause left unresolved
twice in a row, or an operator stop, halts.

A round may end waiting on an event (``complete --wake-on PATH``): the next round starts when the
path exists, a ruling arrives, an owed item closes or the time limit passes, and such a chosen wait
never counts as a round without progress. Rulings (``note --kind ruling``) reach the planner at its
next ``note``. Every handoff ends with one ``## Main path`` line, tracked across rounds.

    up [--for 8h] | watch | run [--dry-run] | status | stop-after-round | stop-in 8h | stop
    clear-halt | complete --outcome ... [--wake-on PATH] | note --kind ... --text ...
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import textwrap
import time
import tty
import urllib.request
import uuid
import zoneinfo
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("ROUND_SUPERVISOR_ROOT", Path(__file__).resolve().parents[1]))
STATE = ROOT / ".agent-runs" / "supervisor"  # .agent-runs/ is already gitignored by bootstrap


def project_config(root: Path = ROOT) -> dict[str, Any]:
    return loop_models.load_config(root, for_controls=True)


def _load(name: str) -> Any:
    """scripts/<name>.py, beside this file: loop_models (the role/model table) or lanes."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look their module up there
    spec.loader.exec_module(mod)
    return mod


loop_models = _load("loop_models")
_LANES = _load("lanes")
ledger = _load("round")  # round.py: the [goal] status reader shared with `round.py assign`
LIMIT_RE = _LANES.LIMIT_RE  # one wording list for the planner's screen and lane logs
short_slug = _LANES.short_slug  # one naming rule for planner, loop and lane tabs (Herdr's 32 chars)
HERDR_NAME_MAX, SLUG_MAX = _LANES.HERDR_NAME_MAX, _LANES.SLUG_MAX


def repo_names(root: Path, config: dict[str, Any]) -> dict[str, str]:
    """Herdr agent names are global across projects, so every name carries this repo's slug.

    The slug is `[supervisor] name` from .agent/config.toml, else the checkout's directory name,
    shortened to fit Herdr's 32-character limit (see :func:`short_slug`).
    """
    slug = short_slug(str(config.get("supervisor", {}).get("name") or root.name))
    return {
        "slug": slug,
        "agent": f"round-planner-{slug}",
        "loop_tab": f"round-loop-{slug}",
        "lane_prefix": f"live-{slug}-",
        "manager": f"loop-manager-{slug}",
    }


def is_manager(agent: dict[str, Any], config: dict[str, Any], names: dict[str, str]) -> bool:
    """The operator's loop-manager session: it watches the loop, so it never blocks a start.

    Matched only by its Herdr agent name (`loop-manager-<slug>`, or any name in
    `[supervisor] manager_names`). A terminal title is not enough: any session that once ran the
    loop-manager command, a planner included, would then stop blocking a second supervisor.
    """
    wanted = {names["manager"], *config.get("supervisor", {}).get("manager_names", [])}
    owner = manager_owner().get("pane")
    return agent.get("name") in wanted or bool(owner and agent.get("pane_id") == owner)


def manager_dir(root: Path | None = None) -> Path:
    return (root or ROOT) / ".agent-runs" / "loop-manager"


def manager_owner(root: Path | None = None) -> dict[str, Any]:
    """owner.json: the pane that manages this loop, and the panes it replaced."""
    try:
        data = json.loads((manager_dir(root) / "owner.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


CONFIG = project_config()
NAMES = repo_names(ROOT, CONFIG)
AGENT = NAMES["agent"]
TAB_LABEL = NAMES["agent"]
LANE_PREFIX = NAMES["lane_prefix"]
BRANCH = CONFIG.get("project", {}).get("default_branch", "main")
# Unattended sessions cannot answer approval dialogs; `auto` lets the round run. Set
# [supervisor] permission_mode in .agent/config.toml to choose another mode.
PERMISSION_MODE = str(CONFIG.get("supervisor", {}).get("permission_mode") or "auto")
PLANNER_KINDS = loop_models.HARNESSES  # preserve legacy planner CLI choices
FALLBACKS = loop_models.FALLBACKS


def planner_arguments(
    kind: str,
    session: str,
    round_no: int,
    extra: Sequence[str] = (),
    *,
    model: str = "",
    effort: str = "",
) -> list[str]:
    """Native CLI flags for starting a fresh supervised planner session."""
    if kind not in PLANNER_KINDS:
        raise ValueError(f"unsupported planner harness: {kind}")
    if kind == "claude":
        args = ["--session-id", session, "-n", f"round-{round_no}"]
        args += loop_models.unattended_args(kind, PERMISSION_MODE)
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        return [*args, *extra]
    if kind == "agy":
        args = loop_models.unattended_args(kind)
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        return [*args, *extra]
    if kind == "codex":
        args = loop_models.unattended_args(kind)
        if model:
            args += ["--model", model]
        if effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        return [*args, *extra]
    args = loop_models.unattended_args(kind)
    if model:
        args += ["-m", model]
    return [*args, *extra]


PROJECT_LOGS = Path.home() / ".claude" / "projects" / re.sub(r"[/.]", "-", str(ROOT))
RESET_IN_RE = re.compile(r"\bresets? in ((?:\d+(?:\.\d+)?[dhms])+)", re.I)
RESET_AT_RE = re.compile(
    r"\b(?:resets?|continue automatically)(?: at| on)? "
    r"(?:(?P<mon>[a-z]{3})[a-z]* (?P<day>\d{1,2})(?:,| at)? )?(?:at )?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))? ?(?P<ap>[ap]m)\b(?: \((?P<tz>[\w/+-]+)\))?",
    re.I,
)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
LANES = Path(__file__).resolve().with_name("lanes.py")
SCRIPT = Path(__file__).name


def entry(name: str) -> Path:
    """The project's own scripts/<name> when present (a shared install puts a shim there), else the
    file beside this one. Prompts and launches name it, so they always run against this project."""
    local = ROOT / "scripts" / name
    return local if local.is_file() else Path(__file__).resolve().with_name(name)

ROUND_PROMPT = """You are the orchestrator of supervised round {round}, in a fresh session.
Run /takeoff (.agent/commands/takeoff.md) for orientation, then (overriding its "stop") run exactly
one full round: /plan-round, /execute-task in isolated lanes, /review-round, fix simple findings or
dispatch fixers, /merge-round, /reconcile, /handoff. Keep the round ledger with
python3 scripts/round.py throughout. Decide routine choices as recommended; record significant
decisions in HANDOFF.md.
- Merge only within the merge authority in .agent/config.toml. If that authority is not yours,
  park approved PRs in HANDOFF.md as owed to the operator and open a dashboard item for them.
  If it is delegated to you, merge only through python3 scripts/merge_guard.py; raw gh pr merge
  stays denied.
- Before planning new work, run python3 {lanes} status and take over every finished lane it or
  HANDOFF.md names: done (write-up owed), blocked or dead (check its result and its PR; an idle
  agent is not a finished lane). Record it if it is not recorded yet, then mark it with
  python3 {lanes} recorded <lane> --note "<round, PR>". Lanes still running stay carried.
- Create each lane worktree with python3 {lanes} worktree <lane> --branch <branch> [--from <ref>];
  it prints the path, on local disk when this checkout is on a network share. Write nothing a
  review page or another project must read into it: copy that under the main checkout.
- Live or long work runs only as Herdr lanes, started with
  python3 {lanes} start <lane> --cwd <lane worktree> (--cmd <script> | --agent <kind>
  [--role increment|review|watch] [--model <model>]), which names the agent and tab
  {lane_prefix}<lane> in this workspace, refuses duplicates and records pid, log and exit code;
  never create a Herdr workspace. Never wait for a lane to finish: carry
  it in HANDOFF.md and end the round. Never relaunch, duplicate or take over a carried lane; each
  continues across rounds until it completes. A dead lane is resumed with the command status prints.
  Stop a carried lane, and record its resume step, only when a ruling names it or gives another
  item its resource, or when it holds a resource the main path needs, is off the main path and can
  be resumed.
- After /merge-round and again before /handoff run python3 {lanes} cleanup --go. It closes
  finished lanes' tabs and removes their worktrees by rule; carry every lane it holds, with its
  reason, in HANDOFF.md. Never close lane tabs or remove lane worktrees by hand.
- Build inside the lane's worktree (its own target/), which cleanup removes with it. Do not point
  CARGO_TARGET_DIR or other build output at /tmp or a shared folder; cleanup deletes a cargo target
  dir outside the worktrees once it has been idle 3 hours.
- HANDOFF.md must name every carried lane: its tab, owner, what it is doing, how to check it, what
  resource it holds, whether it can be resumed, and that it carries over.
- HANDOFF.md ends with one line under "## Main path", on a halt too: the first unfinished step of
  the project's current direction, as
    <item>: running | blocked on <one cause> | owner: planner|manager|operator | since round N
  The owner is the operator only for what the manager may not decide (outward-facing,
  irreversible or spending steps, answers only the operator has).
- While waiting on CI or subagents, keep a background wake-up armed so the session resumes.
- A blocked main path is not a halt. Choose lanes in this order and stop there: 1. remove the
  blocker (diagnose, fix, preempt a resource, decide as recommended); 2. prepare the next
  main-path steps offline; 3. other ready backlog items. Do not invent work to fill a round: if
  nothing qualifies, run no lanes and wait (complete --wake-on, below).
- Report news for the operator's dashboard, plain language, one line, only what they would want to
  know: python3 {script} note --kind KIND --text "..." --ref "<record>"
  KIND: result (a significant outcome), issue (a significant obstacle), decision (a significant one
  you made), open (a decision owed by the operator; --ref and --default "<what you do if
  unanswered>" are required; carry on with the default at once unless the step is irreversible,
  and note --close REF when it is settled). A problem states its cause. Expect a handful per
  round, not a diary. At each phase change also run: note --kind stage --text "<phase>".
- note prints any RULING from the operator or their loop manager that you have not seen yet. A
  ruling that stops, starts or re-orders work is carried out in this round; the decision record
  at reconcile is its record, not its gate. Never open a question on a ref that has a ruling.
- Your very last action, after every subagent has finished and handoff has validated:
    python3 {script} complete --outcome continue
  When the round waits on the main path (a running lane, or nothing qualifies), add
  --wake-on <path, e.g. the main-path lane's runner.rc> [--wake-after 90m]: the next round starts
  when that path exists, a ruling arrives, an owed item is closed, or the time runs out. Such a
  round is a wait, not a lack of progress. If only an external event can unblock every lane, use
  --outcome wait --cause <code> --reason "<why>" [--until <ISO time it clears>] (add --wake-on
  to end the wait early when a path appears). Only for a reached goal, an operator instruction or
  an obstacle no lane can work around, use --outcome halt --cause <code> --reason "<why>"; the
  supervisor then runs a diagnosing round first. Then end your turn; a new session takes the next
  round.
"""
BACKLOG_STEP = "3. other ready backlog items."
GOAL_STEP = "3. a red goal row this repo owns, or a repair of an in-flight assignment (below)."
GOAL_CAUSE = "goal-blocked"
OPEN_CLASSES = ("epistemic", "critical", "goal")
GOAL_RULES = """- Goal rows ([goal] in .agent/config.toml): this repo is {repo}; its red rows now: {red}.
  Assign only a red row it owns (python3 scripts/round.py assign ... --row <ID>) or a repair of an
  in-flight assignment (--repair <ASSIGNMENT>); round.py refuses anything else. With neither, run
  no lanes and end with python3 {script} complete --outcome wait --cause goal-blocked --reason
  "<why>": no session starts until one of this repo's rows changes, the goal file changes or a
  ruling arrives. A goal wait is a success; never ask the operator "what next?".
- Fix cap: at most two repair results per assignment; round.py record refuses a third without
  --ruling. Fix only blocking findings (review-round); after two repairs merge with the residuals
  filed as one follow-up if the gate is green, else park it.
- note --kind open also needs --class epistemic|critical|goal (critical: irreversible, legal,
  spending, credentials, or only the operator can do it). Decide anything else as recommended
  and record it with --kind decision. Notices are news (result, issue), never open.
"""
DIAGNOSE_PROMPT = """DIAGNOSING ROUND. The supervisor stopped normal planning because: {reason}.
Do not retry the same plan. This round's job is to find out why the loop made no progress and to
fix that cause:
1. Reconcile first (/reconcile): take over or record every lane, PR and ledger entry of the
   failed or empty rounds, so nothing is left half-open.
2. Classify the cause, with evidence from the repository, PRs, lane tabs and news:
   executor-limit (usage limits, refused launches), backlog-exhausted (nothing plannable under
   the current priorities), blocked-on-operator (an owed decision or input), tool-broken (a script,
   gate or CI path fails), lanes-failing (lanes keep dying or returning nothing), or other.
3. Act on it: switch harness, re-rank or split backlog items so something is plannable, plan a
   lane that repairs a broken tool, or turn a block into a precise owed item with a dashboard
   `open` note. Then plan and run whatever work that unlocks, as in a normal round.
4. End with --outcome continue if you acted. If only an external event can unblock every lane,
   end with --outcome wait --cause <code> --reason "<evidence>" [--until <ISO time>]. If no lane
   can work around it, end with --outcome halt --cause <code> --reason "<evidence>". The same cause
   twice in a row halts the loop for the operator.
Then continue with the normal round instructions below.

"""


def model_table() -> dict[str, dict[str, list[str]]]:
    """The table of models this process runs on. Without one nothing may start: ModelError naming
    the file and the reason."""
    path = ROOT / ".agent" / "config.toml"
    try:
        table = loop_models.parse_table(CONFIG)
        if not table:
            loop_models.load_table(ROOT)  # says why when the file exists but cannot be read
    except loop_models.ModelError as exc:
        raise loop_models.ModelError(f"{path}: {exc}") from exc
    if not table:
        reason = "has no [supervisor.models] table" if path.exists() else "is missing"
        raise loop_models.ModelError(f"{path} {reason}; see .agent/config.example.toml")
    return table


def settle_planner_model(planner: str, model: str) -> str:
    """The planner's model from the table, before anything starts. A refusal ends the command and
    is posted to the news once a round: nobody may be looking at this terminal."""
    try:
        return loop_models.resolve(model_table(), planner, "planner", model)
    except loop_models.ModelError as exc:
        text = f"The loop did not start: {exc}".replace(f"{ROOT}/", "")[:NOTE_MAX]
        with contextlib.suppress(OSError, ValueError):  # the refusal stands without its note
            current = (_load(STATE / "current.json") or {}).get("round")
            if not any(
                isinstance(e, dict) and (e.get("text"), e.get("round")) == (text, current)
                for e in read_news()
            ):
                news("issue", text, "models")
        sys.exit(f"refusing: {exc}")


def goal_rules(text: str, config: dict[str, Any]) -> str:
    """The round prompt for a repo with a [goal]: its lane order and rules; unchanged without."""
    goal = config.get("goal")
    if not goal:
        return text
    try:
        rows = ledger.goal_rows(ledger.goal_section(config), ROOT)
        red = [k for k, r in rows.items() if r.get("owner") == goal["repo"] and r.get("state") == "red"]
        seen = ", ".join(sorted(red)) or "none"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        seen = f"unknown, the status cannot be read ({exc})"[:200]
    rules = GOAL_RULES.format(repo=goal.get("repo"), red=seen, script=entry(SCRIPT))
    refresh = goal.get("refresh")
    if refresh is not None:
        ok = isinstance(refresh, list) and refresh and all(
            isinstance(a, str) and a and "\n" not in a and "\r" not in a for a in refresh
        )
        rules += (
            f"- After merging work for a row, refresh its status: {shlex.join(refresh)}"
            " (the row stays red until this check passes).\n"
            if ok
            else "- [goal] refresh in .agent/config.toml is malformed (needs a list of one-line strings);"
            " tell the operator with note --kind open --class critical.\n"
        )
    return text.replace(BACKLOG_STEP, GOAL_STEP) + rules


def goal_signature(config: dict[str, Any] | None = None, rows: dict[str, Any] | None = None) -> str:
    """What a goal wait watches: state and detail of this repo's rows, and the goal file."""
    config = CONFIG if config is None else config
    goal = ledger.goal_section(config)
    if goal is None:
        raise ValueError("no [goal] section in .agent/config.toml")
    rows = ledger.goal_rows(goal, ROOT) if rows is None else rows
    mine = {k: [r.get("state"), r.get("detail")] for k, r in rows.items() if r.get("owner") == goal["repo"]}
    file = ROOT / Path(str(goal.get("file") or "")).expanduser() if goal.get("file") else None
    digest = hashlib.sha256(file.read_bytes()).hexdigest() if file and file.is_file() else ""
    return hashlib.sha256(json.dumps([mine, digest], sort_keys=True).encode()).hexdigest()


def harness_rules(config: dict[str, Any], unavailable: Sequence[str] = ()) -> str:
    """Round-prompt rules for `[supervisor] models` and `lane_harnesses`; empty without either."""
    sup = config.get("supervisor", {})
    table = loop_models.parse_table(config)
    lines = loop_models.prompt_rules(table)
    order = [str(h) for h in sup.get("lane_harnesses") or []]
    if unavailable:
        lines.append("- At quota: " + ", ".join(unavailable) + ". Do not dispatch new work there.")
    if order and unavailable:
        order = [h for h in order if h not in unavailable]
        if not order:
            order = [h for h in FALLBACKS if h not in unavailable and table.get(h, {}).get("increment")]
    if not order:
        return "\n".join(lines) + "\n" if lines else ""
    commands = sup.get("harness_commands", {})
    lines += [
        "- Executor harnesses, in order of preference: " + ", ".join(order) + ".",
        "  Start each executor lane with the first available one. When a harness hits a usage limit",
        "  or its launch is refused, start the lane with the next one; never wait or halt over it.",
        "  Record the harness used for each lane in HANDOFF.md. Open lane tabs with",
        "  --cwd <lane worktree> so the executor runs in its own checkout.",
    ]
    for name in order:
        if commands.get(name):
            default = (table.get(name, {}).get("increment") or ["{model}"])[0]
            template = commands[name]
            # Installed Codex templates call exec directly. Include the same effort as a lane.
            if (name == "codex" and default != "{model}" and template.startswith("codex exec -m {model} ")
                    and "model_reasoning_effort" not in template):
                flags = loop_models.launch_args(table, name, default, "increment")
                template = template.replace("-m {model}", shlex.join(flags), 1)
            lines.append(f"  {name}: {template.replace('{model}', default)}")
    return "\n".join(lines) + "\n"


def parse_reset(text: str, now: float) -> float | None:
    """When a limit notice says the limit resets, as a timestamp; None when it names no time.

    Reads "Resets in 3h40m1s", "resets 3pm (Europe/Helsinki)", "resets Dec 18, 2pm (UTC)",
    "Resets Dec 24 at 3:59 PM" and "set to continue automatically at 2pm". The last one on the
    screen counts; a time without a zone is local. The result may lie in the past: a notice
    outlives its limit."""
    found = max(
        (m for rx in (RESET_IN_RE, RESET_AT_RE) for m in rx.finditer(text)),
        key=lambda m: m.start(),
        default=None,
    )
    if found is None:
        return None
    if found.re is RESET_IN_RE:
        units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        parts = re.findall(r"(\d+(?:\.\d+)?)([dhms])", found.group(1).lower())
        return now + sum(float(n) * units[u] for n, u in parts)
    zone = None
    if found["tz"]:
        with contextlib.suppress(Exception):  # an unknown zone name reads as local time
            zone = zoneinfo.ZoneInfo(found["tz"])
    stamp = datetime.datetime.fromtimestamp(now, zone)
    base = stamp if zone else stamp.astimezone()
    hour = int(found["hour"]) % 12 + (12 if found["ap"].lower() == "pm" else 0)
    try:
        at = base.replace(hour=hour, minute=int(found["min"] or 0), second=0, microsecond=0)
        if found["mon"]:
            at = at.replace(month=MONTHS.index(found["mon"].lower()) + 1, day=int(found["day"]))
            if base - at > datetime.timedelta(days=180):  # "Jan 2" read in late December
                at = at.replace(year=at.year + 1)
        elif base - at > datetime.timedelta(hours=12):  # "3am" read in the evening
            at += datetime.timedelta(days=1)
    except ValueError:  # not a month, or not a date
        return None
    return at.timestamp()


def limit_notice(screen: str, now: float) -> tuple[bool, float | None]:
    """Whether the screen shows a usage-limit notice, and the reset time it names, if any."""
    if not LIMIT_RE.search(screen):
        return False, None
    return True, parse_reset(screen, now)


SILENT_NUDGE = (
    "Supervisor: this session has been silent for {minutes} minutes and round {round} is not "
    "complete. Re-check every pending subagent, PR and CI state directly, act on what you find, "
    "arm a heartbeat. If nothing is left, run handoff and the complete command."
)
PROGRESS_NUDGE = (
    "Supervisor: no outward progress (main, PR heads, round manifests) for {minutes} minutes. "
    "Name what the round is waiting on and unblock it. Do not wait on live lanes: carry them. If "
    "this round cannot advance, run reconcile and handoff, then the complete command."
)
DENIED_NUDGE = (
    "Supervisor: the approval dialog went unanswered, so that action was refused. Do it another "
    "way, or park it in HANDOFF.md as owed to the operator, and continue the round."
)
OPERATOR_HALT = (
    "operator halt: do not clear it, do not restart, start lanes or merge; only the operator "
    "clears it"
)
PLANNER_HALT = (
    "Supervisor: operator halt. Stop after your current command: start no lanes, merge and push "
    "nothing. Note in HANDOFF.md where you stopped, then end your turn."
)
LIMIT_RESUME = (
    "Supervisor: the usage limit that stopped this session should have reset. Continue round "
    "{round} from where you stopped. If the limit is still in force, do nothing: the supervisor "
    "waits again."
)


@dataclass(frozen=True)
class Config:
    poll_s: int = 60
    fingerprint_s: int = 300
    silence_s: int = 45 * 60  # above the 25-minute heartbeat
    no_progress_s: int = 3 * 3600
    nudge_gap_s: int = 45 * 60
    blocked_s: int = 5 * 60  # nobody answers a dialog in an unattended round
    settle_s: int = 10 * 60
    round_cap_s: int = 12 * 3600
    limit_max_s: int = 6 * 3600  # a limit notice that names no reset time
    limit_margin_s: int = 5 * 60  # waited after the reset time a notice names
    limit_reset_max_s: int = 8 * 86400  # a named reset further away than this is not believed
    max_nudges: int = 3
    max_recycles: int = 2
    max_no_advance: int = 3
    max_same_cause: int = 2  # the same unresolved cause twice in a row is a real halt
    wait_max_s: int = 12 * 3600
    gap_s: int = 60


@dataclass
class Tracker:
    """Per-round watchdog memory, plus the across-round breaker counters."""

    round: int = 0
    started: float = 0.0
    last_progress: float = 0.0
    last_nudge: float = 0.0
    nudges: int = 0
    blocked_since: float | None = None
    done_since: float | None = None
    limited_since: float | None = None
    limit_until: float | None = None  # the reset time the limit notice named
    limit_probes: int = 0  # "continue" prompts sent after a limit, since the last progress
    limited_total: float = 0.0  # time this round spent waiting on a limit
    had_limit: bool = False
    undelivered: int = 0  # consecutive nudges Herdr could not deliver
    recycles: int = 0
    no_advance: int = 0
    diagnosing: bool = False  # this round reconciles and diagnoses before it plans
    diagnose_reason: str = ""
    last_cause: str = ""
    repeats: int = 0
    main_at_start: str = ""


# The round's kind and the breaker's counters, kept in current.json for a restart that adopts it.
KEPT_ACROSS_RESTART = ("diagnosing", "diagnose_reason", "recycles", "no_advance", "last_cause",
                       "repeats")  # fmt: skip


@dataclass(frozen=True)
class Observation:
    now: float
    status: str | None  # Herdr agent_status; None = the agent is gone
    sentinel: dict[str, Any] | None  # already matched to this round
    activity: float  # newest transcript write, subagents included
    limited: bool = False
    limit_until: float | None = None  # the reset time on the limit notice, if it names one
    stop_now: bool = False
    stop_after_round: bool = False


@dataclass(frozen=True)
class Action:
    kind: str  # wait|nudge_silent|nudge_progress|deny|resume|next|recycle|halt_requested|wait_requested|diagnose|halt
    reason: str = ""
    cause: str = ""
    until: float | None = None
    wake: dict[str, Any] | None = None  # a wait that also ends on this --wake-on (wait_of)


def _limit_over(t: Tracker, now: float) -> None:
    """Close a usage-limit wait: its time counts neither to the round cap nor as no progress."""
    paused = now - (t.limited_since or now)
    t.limited_total += paused
    t.last_progress = min(now, t.last_progress + paused)
    t.limited_since = t.limit_until = None


def decide(cfg: Config, t: Tracker, o: Observation) -> Action:
    """The whole policy; mutates only the tracker's timers."""
    if o.stop_now:
        return Action("halt", "operator stop")
    if o.sentinel is not None:
        if o.status == "working":
            t.done_since = t.done_since or o.now
            if o.now - t.done_since < cfg.settle_s:
                return Action("wait", "sentinel written; agent settling")
        if o.stop_after_round:
            return Action("halt", "operator stop after round")
        outcome, reason = o.sentinel.get("outcome"), str(o.sentinel.get("reason", ""))
        cause = str(o.sentinel.get("cause") or "unspecified")  # stable, so repeats count
        if outcome == "halt":  # diagnosed first; only an unresolved repeat really halts
            return Action("halt_requested", f"round asked to halt: {reason}", cause=cause)
        if outcome == "wait" and o.sentinel.get("goal"):  # a goal wait is a success, not a cause
            return Action("next", "round complete: goal wait")
        if outcome == "wait":
            until = o.sentinel.get("until")
            return Action(
                "wait_requested", reason, cause=cause, until=float(until) if until else None
            )
        return Action("next", "round complete")
    if o.status is None:
        return Action("recycle", "agent is gone without completing the round")

    if o.status == "blocked":
        t.blocked_since = t.blocked_since or o.now
        if o.now - t.blocked_since >= cfg.blocked_s:
            t.blocked_since = None
            return Action("deny", "approval dialog timed out")
        return Action("wait", "blocked on a dialog")
    t.blocked_since = None

    # Give the supervisor a deadline for switching or waiting for a reset (default limit_max_s).
    # Then ask the planner to continue. Those prompts are bounded like nudges,
    # so a stale notice on a stuck session cannot hold the round forever.
    limited = o.limited and t.limit_probes < cfg.max_nudges
    if limited and t.limited_since is None and o.now - t.last_nudge < cfg.limit_margin_s:
        limited = False  # just prompted: the planner gets time to answer before the notice counts
    if limited:
        if t.limited_since is None:  # the reset time is read once: "resets in 3h" ages on screen
            t.limited_since, t.had_limit = o.now, True
            if o.limit_until is not None and o.limit_until - o.now <= cfg.limit_reset_max_s:
                t.limit_until = o.limit_until
        if t.limit_until is not None:
            end = t.limit_until + cfg.limit_margin_s
            stamp = time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t.limit_until))
            reason = f"usage limit until {stamp}"
        else:
            end, reason = t.limited_since + cfg.limit_max_s, "usage limit"
        if o.now < end:
            return Action("wait", reason, cause="planner-limit", until=end)
        _limit_over(t, o.now)
        t.limit_probes += 1
        return Action("resume", "the usage limit should have reset")
    if t.limited_since is not None:  # the notice went away by itself
        _limit_over(t, o.now)

    if o.now - t.started - t.limited_total >= cfg.round_cap_s:
        return Action("recycle", "round exceeded its time cap")

    silent = o.now - max(o.activity, t.last_nudge, t.started) >= cfg.silence_s
    stuck = o.now - t.last_progress >= cfg.no_progress_s
    if not (silent or stuck):
        return Action("wait")
    if o.now - t.last_nudge < cfg.nudge_gap_s:
        return Action("wait", "nudge spacing")
    if t.undelivered >= cfg.max_nudges:  # the supervisor could not act; the planner was not silent
        return Action("recycle", f"{t.undelivered} nudges could not be delivered")
    if t.nudges >= cfg.max_nudges:
        return Action("recycle", f"{t.nudges} nudges without outward progress")
    return Action("nudge_silent" if silent else "nudge_progress")


def after_round(
    cfg: Config,
    t: Tracker,
    *,
    recycled: bool,
    main_sha: str,
    waited: bool = False,
    limited: bool = False,
    goal_wait: bool = False,
) -> Action | None:
    """Circuit breaker between rounds: a frozen default branch or repeated recycles call for a
    diagnosing round, never a blind retry. An advance of the default branch resets every counter.
    A round that ended waiting on the main path (``complete --wake-on``) is not counted as a round
    without an advance: it chose to wait rather than fill the round. A round that met a usage limit
    (``limited``) and did not advance is not counted at all: a limit says nothing about the work.
    A goal wait (``goal_wait``) is a success: it resets the no-advance count and the cause count,
    even after a diagnosing round at the threshold."""
    advanced = bool(main_sha) and main_sha != t.main_at_start
    if goal_wait:
        t.no_advance, t.last_cause, t.repeats = 0, "", 0
        t.recycles = t.recycles + 1 if recycled else 0
        return None
    if limited and not advanced:
        return None
    t.no_advance = 0 if advanced else t.no_advance + (0 if waited else 1)
    t.recycles = t.recycles + 1 if recycled else 0
    if advanced:
        t.last_cause, t.repeats = "", 0
    if t.recycles >= cfg.max_recycles:
        return Action("diagnose", f"{t.recycles} consecutive recycled rounds", cause="recycled")
    if t.no_advance >= cfg.max_no_advance:
        return Action(
            "diagnose", f"{BRANCH} unchanged across {t.no_advance} rounds", cause="no-advance"
        )
    return None


def between_rounds(
    cfg: Config, t: Tracker, ended: Action, breaker: Action | None, *, now: float | None = None
) -> Action:
    """Route the round that just ended: the next round, a diagnosing round, a bounded wait for a
    named external cause, or a real halt when the same cause stays unresolved.

    Causes counted toward the halt: a planner's halt or wait cause, and the breaker's own cause
    (`no-advance`, `recycled`) when a diagnosing round ended without moving the default branch.
    A wait whose `until` is still in the future is pending, not unresolved, so it never escalates.
    A round ending `continue` keeps the count; only an advance of the branch (after_round) resets it.
    """
    start = time.time() if now is None else now

    def unresolved(cause: str) -> bool:
        t.repeats = t.repeats + 1 if cause == t.last_cause else 1
        t.last_cause = cause
        return t.repeats >= cfg.max_same_cause

    if ended.kind in ("halt_requested", "wait_requested"):
        pending = ended.kind == "wait_requested" and (ended.until or 0) > start
        if pending:
            t.last_cause = ended.cause
        elif unresolved(ended.cause):
            t.diagnosing = False
            return Action("halt", f"unresolved after diagnosis: {ended.cause} ({ended.reason})")
        t.diagnosing, t.diagnose_reason = True, ended.reason
        if ended.kind == "wait_requested":
            until = min(ended.until or start + cfg.wait_max_s, start + cfg.wait_max_s)
            return Action("wait", ended.reason, cause=ended.cause, until=max(until, start))
        return Action("diagnose", ended.reason, cause=ended.cause)
    if breaker is not None:
        if t.diagnosing and unresolved(breaker.cause):
            t.diagnosing = False
            return Action("halt", f"unresolved after diagnosis: {breaker.cause} ({breaker.reason})")
        t.diagnosing, t.diagnose_reason = True, breaker.reason
        return breaker
    t.diagnosing = False
    return Action("next", ended.reason)


Run = Callable[[Sequence[str], float], tuple[int, str]]
NOTE_MAX = 140
FEED_KINDS = ("result", "issue", "decision", "open", "ruling", "round", "watchdog", "halt", "health")
HEALTH_WINDOW_S = 15 * 60  # this many seconds hold 3 tick errors: a storm, not a hiccup
HEALTH_EVERY_S = 60 * 60  # at most one health entry of each kind an hour
LANES_HELD_S = 24 * 60 * 60  # a lane worktree held this long is reported, once a day
# Holds that clear on their own (an open PR, a live or carried lane, a busy shell); the others wait
# on someone (raw data to move, uncommitted or unpushed work, no PR) and are what piles up.
SELF_CLEARING_HOLDS = ("open-pr", "lane ", "carried", "busy", "active")
HOLD_RE = re.compile(r"hold (/\S+) \((?:[^)]*)\): (.+)")
NOTE_KINDS = ("result", "issue", "decision", "open", "ruling", "stage")
WAKE_AFTER_DEFAULT = "90m"
MAIN_PATH_RE = re.compile(
    r"(?P<item>[^\n|]+?):\s*(?:running|blocked on (?P<blocker>[^|\n]+?))\s*\|\s*"
    r"owner:\s*(?P<owner>planner|manager|operator)\s*\|\s*since round\s+(?P<since>\d+)"
)
ICONS = {
    "result": ("✔", "32"),
    "issue": ("⚠", "31"),
    "decision": ("◆", "36"),
    "open": ("?", "35"),
    "ruling": ("§", "34"),
    "round": ("↻", "2"),
    "watchdog": ("⏱", "33"),
    "halt": ("■", "31"),
    "health": ("✚", "33"),
}


def _run(cmd: Sequence[str], timeout: float = 90) -> tuple[int, str]:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, done.stdout + done.stderr


def _dump(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def code_version() -> str:
    """The supervisor code on disk now (this file, or the shared clone's under --shim)."""
    digest = hashlib.sha256()
    for path in (Path(__file__), Path(loop_models.__file__), Path(_LANES.__file__)):
        with contextlib.suppress(OSError):
            digest.update(path.resolve().read_bytes())
    return digest.hexdigest()[:12]


def shared_update() -> str:
    """Compare a shim installation with its local pack, using the installer's version format."""
    lock = _load(ROOT / ".agent/pack.lock") or {}
    scripts = Path(__file__).resolve().parent
    if lock.get("shared") != str(scripts):
        return ""
    rc, out = _run(["git", "-C", str(scripts.parent), "describe", "--tags", "--always"], 5)
    return out.strip() if not rc and out.strip() != lock.get("pack") else ""


def log(message: str) -> None:
    line = f"{time.strftime('%FT%TZ', time.gmtime())} {message}"
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "supervisor.log").open("a") as fh:
        fh.write(line + "\n")
    with contextlib.suppress(OSError):  # a closed terminal must not take the supervisor down
        print(line, flush=True)


def own_workspace() -> list[str]:
    """`--workspace <id>` for the supervisor's own Herdr workspace.

    Without it `tab create` uses whichever workspace is focused, so a planner could open in another
    repo's workspace. preflight refuses to run without HERDR_WORKSPACE_ID.
    """
    workspace = os.environ.get("HERDR_WORKSPACE_ID", "")
    return ["--workspace", workspace] if workspace else []


class Herdr:
    def __init__(self, run: Run = _run) -> None:
        self.run = run

    def _json(self, *args: str, timeout: float = 90) -> dict[str, Any]:
        rc, out = self.run(["herdr", *args], timeout)
        if rc:
            raise RuntimeError(f"herdr {' '.join(args)}: {out[:300]}")
        result: dict[str, Any] = json.loads(out)["result"]
        return result

    def agents(self) -> list[dict[str, Any]]:
        agents: list[dict[str, Any]] = self._json("agent", "list")["agents"]
        return agents

    def agent(self, name: str = AGENT) -> dict[str, Any] | None:
        return next((a for a in self.agents() if a.get("name") == name), None)

    def new_tab(self) -> tuple[str, str]:
        made = self._json(
            "tab", "create", *own_workspace(), "--cwd", str(ROOT), "--label", TAB_LABEL, "--no-focus",
            "--env", f"ROUND_SUPERVISOR_ROOT={ROOT}",
        )  # fmt: skip
        return made["tab"]["tab_id"], made["root_pane"]["pane_id"]

    def start(
        self,
        pane: str,
        session: str,
        round_no: int,
        extra: Sequence[str],
        *,
        planner: str = "claude",
        model: str = "",
        effort: str = "",
    ) -> None:
        args = planner_arguments(planner, session, round_no, extra, model=model, effort=effort)
        self._json(
            "agent", "start", AGENT, "--kind", planner, "--pane", pane, "--timeout", "120000",
            "--", *args,
            timeout=150,
        )  # fmt: skip

    def prompt(self, text: str) -> tuple[int, str]:
        return self.run(["herdr", "agent", "prompt", AGENT, text], 60)

    def keys(self, *keys: str) -> None:
        self.run(["herdr", "agent", "send-keys", AGENT, *keys], 30)

    def screen(self) -> str:
        return self.run(["herdr", "agent", "read", AGENT, "--source", "visible"], 30)[1]

    def close_tab(self, tab: str) -> None:
        self.run(["herdr", "tab", "close", tab], 30)

    def notify(self, title: str, body: str) -> None:
        self.run(["herdr", "notification", "show", title, "--body", body, "--sound", "request"], 30)


def main_sha(run: Run = _run) -> str:
    rc, out = run(["git", "ls-remote", "origin", f"refs/heads/{BRANCH}"], 60)
    return out.split()[0] if rc == 0 and out.strip() else ""


def fingerprint(run: Run = _run) -> str | None:
    """Outward state of the project; None when a probe failed (never counts as a change)."""
    sha = main_sha(run)
    rc, prs = run(["gh", "pr", "list", "--json", "number,headRefOid"], 60)
    if not sha or rc:
        return None
    manifests = sorted(
        f"{p}:{p.stat().st_mtime_ns}" for p in (ROOT / ".agent-runs").glob("*/round.json")
    )
    return json.dumps([sha, sorted(prs.split()), manifests])


def newest_activity(session: str, floor: float) -> float:
    base = PROJECT_LOGS
    paths = [base / f"{session}.jsonl", *(base / session / "subagents").glob("**/*.jsonl")]
    return max([floor, *(p.stat().st_mtime for p in paths if p.exists())])


def read_sentinel(round_no: int) -> dict[str, Any] | None:
    data = _load(STATE / "complete.json")
    return data if data and data.get("round") == round_no else None


class Supervisor:
    def __init__(
        self,
        cfg: Config,
        extra: Sequence[str],
        herdr: Herdr | None = None,
        prompt: str = ROUND_PROMPT,
        *,
        planner: str = "",
        planner_model: str = "",
        planner_effort: str = "",
    ) -> None:
        sup = CONFIG.get("supervisor", {})
        self.planner = planner or str(sup.get("planner", "claude"))
        if self.planner not in PLANNER_KINDS:
            raise ValueError(f"unsupported planner harness: {self.planner}")
        self.planner_model = planner_model or str(sup.get("planner_model", ""))
        self.planner_effort = planner_effort or str(sup.get("planner_effort", ""))
        self.preferred = self.planner, self.planner_model
        self.limits: dict[str, float] = {}
        self.pending_round: tuple[int, bool] | None = None
        self.startup_polls = 0
        self.prompt = prompt
        self.cfg, self.extra, self.herdr = cfg, tuple(extra), herdr or Herdr()
        self.t = Tracker()
        self.tab = ""
        self.session = ""
        self.activity = 0.0
        self.activity_marker: tuple[Any, str] | None = None
        self.print_last = ""
        self.fp: str | None = None
        self.fp_at = 0.0
        self.lanes_at = 0.0
        self.wait: dict[str, Any] | None = None  # set between a --wake-on round and the next
        self.version = code_version()
        self.notified_update = None
        self.errors: list[float] = []
        self.health_at: dict[str, float] = {}
        self.held_since: dict[str, float] = {}  # lane worktree -> when cleanup first held it

    def health(self, key: str, text: str, now: float, every: float = HEALTH_EVERY_S) -> None:
        """A throttled news entry for a fault that would otherwise only reach supervisor.log."""
        if now - self.health_at.get(key, -every) >= every:
            self.health_at[key] = now
            news("health", text[:NOTE_MAX], ref=key)

    def tick_failed(self, exc: Exception, now: float) -> None:
        log(f"tick error: {exc!r}")
        self.errors = [at for at in self.errors if now - at < HEALTH_WINDOW_S] + [now]
        if len(self.errors) >= 3:
            minutes = HEALTH_WINDOW_S // 60
            self.health("tick-errors", f"{len(self.errors)} tick errors in {minutes} min: {exc!r}", now)

    def check_version(self, now: float) -> None:
        """Notify the manager at the existing round boundary, once per change and owner."""
        found, pack = code_version(), shared_update()
        changed = found != self.version
        if changed:
            text = f"Supervisor runs {self.version}, disk has {found}: stop-after-round, then up"
            self.health("version", text, now)
        if not changed and not pack:
            self.notified_update = None
            return
        update = (found, pack, manager_owner().get("pane"))
        if update == self.notified_update:
            return
        message = "Reconcile-loop update. "
        if pack:
            message += ("Shared pack changed. Read .agent/commands/loop-manager.md in the pack "
                        "named by .agent/pack.lock and run its installer --dry-run. ")
        if changed:
            message += "Runtime changed. If authorized use stop-after-round then resume with the same settings. "
        message += "Preserve stop requests, waits and carried lanes."
        if tell_manager(message, self.herdr.run):
            self.notified_update = update

    def pin_model(self) -> None:
        """Settle the planner's model before anything starts; never the CLI's own default."""
        named, self.extra = loop_models.take_model(self.extra)
        self.planner_model = settle_planner_model(self.planner, self.planner_model or named)
        self.preferred = self.planner, self.planner_model
        saved = _load(STATE / "planner-limits.json") or {}
        self.limits = {h: until for h, until in saved.items()
                       if h in PLANNER_KINDS and isinstance(until, (int, float)) and until > time.time()}

    def available_planner(self, now: float) -> tuple[str, str] | None:
        """Only explicit planner roles authorize failover, in the effective project profile."""
        primary, pinned = self.preferred
        table = loop_models.parse_table(CONFIG)
        for kind in dict.fromkeys((primary, *FALLBACKS)):
            if self.limits.get(kind, 0) > now:
                continue
            if kind == primary:
                return kind, pinned
            models = table.get(kind, {}).get("planner")
            if not models or re.search("fable|carbon-high|hydrogen", models[0], re.I):
                continue
            if shutil.which(kind):
                return kind, loop_models.resolve(table, kind, "planner")
        return None

    def divert(self, now: float, until: float, *, gone: bool = False) -> bool:
        """Continue the interrupted round without ending the round or touching its lanes."""
        if self.limits.get(self.planner) != until:
            self.limits[self.planner] = until
            _dump(STATE / "planner-limits.json", self.limits)
        if (not gone and not self.available_planner(now)) or stop_requested(now) or read_sentinel(self.t.round):
            return False
        self.end_session()
        if self.herdr.agent() is not None:
            raise RuntimeError("previous planner still present after quota handoff")
        self.audit_models(now)
        self.log_usage()
        self.begin_round(self.t.round, resume=True)
        return True

    def audit_models(self, now: float) -> None:
        """After a round: one dashboard issue when a loop session ran on a model no role lists.

        Covers the time since the previous audit, so lanes that ran between two rounds count too.
        """
        path = STATE / "models_audit.json"
        since = float((_load(path) or {}).get("at") or self.t.started)
        try:
            table = loop_models.parse_table(CONFIG)
            found = loop_models.audit(
                table, since, lanes=loop_models.seen_lanes(path, ROOT), root=ROOT, session=self.session
            )
        except Exception as exc:  # noqa: BLE001 - a check after the fact must not stop the loop
            log(f"model audit failed: {exc!r}")
            return
        _dump(path, {"at": now})
        if found:
            detail = ", ".join(f"{model} x{count} in {where}" for model, where, count in found)
            log(f"round {self.t.round}: models outside the table: {detail}")
            news("issue", f"Models outside the table: {detail}"[:NOTE_MAX], "models")

    def preflight(self, *, allow_other: bool) -> None:
        if os.environ.get("HERDR_ENV") != "1":
            sys.exit("refusing: not inside a Herdr pane")
        if not os.environ.get("HERDR_WORKSPACE_ID"):
            sys.exit("refusing: HERDR_WORKSPACE_ID unset; planner tabs must open in this workspace")
        if (STATE / "HALT").exists():
            sys.exit(f"refusing: {STATE / 'HALT'} exists; see `status`, then `clear-halt`")
        others = [
            a.get("name") or a.get("pane_id")
            for a in self.herdr.agents()
            if a.get("agent") in PLANNER_KINDS
            and a.get("cwd") == str(ROOT)
            and a.get("name") != AGENT
            and a.get("pane_id") != os.environ.get("HERDR_PANE_ID")
            and a.get("agent_status") == "working"
            and not is_manager(a, CONFIG, NAMES)
        ]
        if others and not allow_other:
            sys.exit(f"refusing: other planner sessions are working in {ROOT}: {others}")

    def begin_round(self, round_no: int, *, resume: bool = False) -> None:
        now = time.time()
        self.pending_round = None
        while candidate := self.available_planner(now):
            if resume and ((STATE / "STOP").exists() or read_sentinel(round_no)):
                return
            self.planner, self.planner_model = candidate
            if resume or self.planner != self.preferred[0]:
                message = f"Round {round_no} quota handoff to {self.planner} ({self.planner_model})"
                log(message)
                news("watchdog", message)
            old_tab = self.tab
            try:
                self.launch_planner(round_no, resume)
                self.startup_polls = 2 if self.planner != self.preferred[0] else 0
                return
            except RuntimeError as exc:
                if not self.limits or self.herdr.agent() is not None:
                    raise  # never start over a possibly live planner
                if self.tab != old_tab:
                    self.herdr.close_tab(self.tab)
                self.limits[self.planner] = now + max(self.cfg.limit_margin_s, 60)
                news("issue", f"{self.planner} failed to launch during quota handoff")
                log(f"planner launch failed: {exc}")
        self.pending_round = round_no, resume

    def launch_planner(self, round_no: int, resume: bool) -> None:
        if not resume:
            (STATE / "complete.json").unlink(missing_ok=True)
        self.session = str(uuid.uuid4())
        self.tab, pane = self.herdr.new_tab()
        self.activity, self.activity_marker = 0.0, None
        now = time.time()
        sha = self.t.main_at_start if resume else main_sha(self.herdr.run)
        _dump(
            STATE / "current.json",
            {"round": round_no, "session": self.session, "tab": self.tab, "started": now,
             "main_at_start": sha, "planner": self.planner, "model": self.planner_model,
             "had_limit": resume, **{key: getattr(self.t, key) for key in KEPT_ACROSS_RESTART}},
        )  # fmt: skip
        keep = dataclasses.asdict(self.t)
        keep.update(
            round=round_no, started=now, last_progress=now, last_nudge=0.0, nudges=0,
            blocked_since=None, done_since=None, limited_since=None, main_at_start=sha,
            limit_until=None, limit_probes=0, limited_total=0.0, had_limit=resume, undelivered=0,
        )  # fmt: skip
        self.t = Tracker(**keep)
        time.sleep(2)  # the new tab's shell must reach its prompt
        if self.planner == "claude" and not self.planner_model and not self.planner_effort:
            self.herdr.start(pane, self.session, round_no, self.extra)
        else:
            pinned = loop_models.launch_args(
                loop_models.parse_table(CONFIG), self.planner, self.planner_model, "planner"
            )[2:]  # without the model flag, which planner_arguments adds
            primary = self.planner == self.preferred[0]
            self.herdr.start(
                pane,
                self.session,
                round_no,
                (*(self.extra if primary else ()), *pinned),
                planner=self.planner,
                model=self.planner_model,
                effort=(self.planner_effort if primary else "") or (
                    "low" if self.planner == "codex" and self.planner_model == loop_models.DEFAULTS["codex"][0] else ""
                ),
            )
        text = self.prompt.format(
            round=round_no, script=entry(SCRIPT), lane_prefix=LANE_PREFIX, lanes=entry("lanes.py")
        )
        text = goal_rules(text, CONFIG)
        text += harness_rules(CONFIG, [h for h, until in self.limits.items() if until > now])
        if resume:
            text = (
                f"Resume round {round_no} after a planner quota interruption. Read the current "
                "ledger, supervisor news and rulings, lane status, PRs and handoff first. "
                "Continue unfinished work only. Do not duplicate assignments or repeat merges.\n"
            ) + text
        if self.t.diagnosing:
            text = DIAGNOSE_PROMPT.format(reason=self.t.diagnose_reason) + text
        rc, out = self.herdr.prompt(text)
        if rc:
            raise RuntimeError(f"round prompt refused: {out[:300]}")
        news("round", f"Round {round_no} {'resumed' if resume else 'started'}")
        log(f"round {round_no} started session={self.session} tab={self.tab} main={sha[:8]}")

    def adopt(self) -> bool:
        """A restarted supervisor resumes the live round instead of duplicating it."""
        cur = _load(STATE / "current.json")
        agent = self.herdr.agent()
        if not cur or agent is None:
            return False
        if agent.get("cwd") not in (None, str(ROOT)):
            sys.exit(
                f"refusing: agent {AGENT} belongs to {agent.get('cwd')}; set [supervisor] name"
            )
        self.session, self.tab = cur["session"], cur["tab"]
        if cur.get("planner") and cur.get("model"):
            self.planner, self.planner_model = cur["planner"], cur["model"]
        now = time.time()
        self.t = Tracker(round=cur["round"], started=cur["started"], last_progress=now,
                         main_at_start=cur.get("main_at_start", ""),
                         had_limit=cur.get("had_limit", False),
                         **{key: cur[key] for key in KEPT_ACROSS_RESTART if key in cur})  # fmt: skip
        log(f"adopted round {cur['round']} session={self.session}")
        return True

    def release_lanes(self, now: float) -> None:
        """Release finished lanes between rounds in code, not only when a round remembers to.

        lanes.py cleanup holds anything uncertain (carried, running, open PR, dirty, unpushed, busy,
        raw data); only what it actually removed or closed is logged. A worktree held for a reason
        that waits on someone (raw data, uncommitted work, no PR) for over a day gets a daily
        `health` entry, so held lanes do not pile up unseen.
        """
        mod = _lanes_module()
        if mod is None:
            return
        try:
            loop_models.track_lanes(STATE / "models_audit.json", ROOT)  # the audit reads lane logs
            report = mod.cleanup(root=ROOT, go=True, builds=True)
        except Exception as exc:  # noqa: BLE001 - housekeeping never stops the loop
            log(f"lane cleanup failed: {exc!r}")
            return
        for line in report:
            if line.startswith(("removed ", "closed tab ")):
                log(f"lane cleanup: {line}")
        self.note_held(report, now)

    def note_held(self, report: Sequence[str], now: float) -> None:
        held = {}
        for line in report:
            if (m := HOLD_RE.fullmatch(line)) and not m[2].startswith(SELF_CLEARING_HOLDS):
                held[m[1]] = m[2].split()[0].rstrip(":")
        self.held_since = {p: self.held_since.get(p, now) for p in held}
        old = [p for p, since in self.held_since.items() if now - since >= LANES_HELD_S]
        if old:
            counts = Counter(held[p] for p in old)
            why = ", ".join(f"{n} {reason}" for reason, n in counts.most_common())
            text = f"{len(old)} lane worktrees held over 24 h ({why}); lanes.py cleanup names them"
            self.health("lanes-held", text, now, every=LANES_HELD_S)

    def log_usage(self) -> None:
        """One row per round in gpuqueue's cloud-usage ledger (POST <GQ_URL>/usage/cloud), when
        [supervisor] usage_url or GQ_URL names one. Tokens only: seats have no per-token price."""
        base = os.environ.get("GQ_URL", "").rstrip("/")
        url = CONFIG.get("supervisor", {}).get("usage_url") or (base and f"{base}/usage/cloud")
        if not url:
            return
        try:
            use = loop_models.round_usage(self.planner, ROOT, self.session, self.t.started)
            row = {"project": NAMES["slug"], "provider": self.planner, "unit": "tokens",
                   "sku": use["model"] or self.planner_model, "units": use["tokens"],
                   "note": f"round {self.t.round} planner; {use['detail']}"}  # fmt: skip
            headers = {"Content-Type": "application/json"}
            request = urllib.request.Request(url, json.dumps(row).encode(), headers, method="POST")
            urllib.request.urlopen(request, timeout=5).close()
        except Exception as exc:  # noqa: BLE001 - accounting never stops the loop
            log(f"usage log failed: {exc!r}")

    def end_session(self) -> None:
        """Exit gracefully so the transcript flushes; then close only the tab we created."""
        if self.herdr.agent() is not None:
            self.herdr.keys("esc")
            time.sleep(3)
            self.herdr.prompt("/exit")
            deadline = time.time() + 60
            while time.time() < deadline and self.herdr.agent() is not None:
                time.sleep(3)
        if self.tab:
            self.herdr.close_tab(self.tab)

    def observe(self, now: float) -> Observation:
        agent = self.herdr.agent()
        status = agent.get("agent_status") if agent else None
        if self.planner == "claude":
            activity = newest_activity(self.session, self.t.started)
        else:
            screen = self.herdr.screen() if agent else ""
            marker = (agent.get("state_change_seq") if agent else None, screen)
            if marker != self.activity_marker:
                self.activity_marker = marker
                self.activity = max(self.t.started, now)
            activity = max(self.t.started, self.activity)
        limited, limit_until = False, None
        if status is not None and now - activity >= self.cfg.poll_s * 5:
            limited, limit_until = limit_notice(self.herdr.screen(), now)
        return Observation(
            now=now,
            status=status,
            sentinel=read_sentinel(self.t.round),
            activity=activity,
            limited=limited,
            limit_until=limit_until,
            stop_now=(STATE / "STOP").exists(),
            stop_after_round=stop_requested(),
        )

    def refresh_progress(self, now: float) -> None:
        if now - self.fp_at < self.cfg.fingerprint_s:
            return
        self.fp_at = now
        loop_models.track_lanes(STATE / "models_audit.json", ROOT)  # before a cleanup removes them
        new = fingerprint(self.herdr.run)
        if new is None:
            return
        if self.fp is not None and new != self.fp:
            self.t.last_progress, self.t.nudges = now, 0
            self.t.undelivered = self.t.limit_probes = 0
            log("outward progress")
        self.fp = new

    def check_dead_lanes(self, now: float) -> None:
        """One dashboard issue per episode for a carried lane whose process is gone.

        The planner never relaunches a carried lane by itself, so a dead one (a review server, a
        long sweep) would stay dead unnoticed. Reported labels persist in `dead_lanes.json` and
        clear once the lane is no longer dead, so a later death is reported again.
        """
        if now - self.lanes_at < self.cfg.fingerprint_s:
            return
        self.lanes_at = now
        mod = _lanes_module()
        if mod is None:
            return
        try:
            rows = mod.status_rows(ROOT)
            handoff = ROOT / "HANDOFF.md"
            carried = mod.carried_lines(handoff.read_text() if handoff.is_file() else "")
        except Exception:  # noqa: BLE001 - an optional helper must not stop the round
            return
        dead = {}
        for row in rows:
            names = [str(row.get(k) or "") for k in ("label", "lane", "cwd")]
            if row.get("state") == "dead" and mod._is_carried([n for n in names if n], carried):
                dead[str(row["label"])] = str(row.get("resume_cmd") or "")
        path = STATE / "dead_lanes.json"
        reported = set((_load(path) or {}).get("labels", []))
        fresh, now_dead = dead_lane_episodes(set(dead), reported)
        for label in fresh:
            news(
                "issue",
                f"Carried lane {label} is dead; resume it or stop carrying it"[:NOTE_MAX],
                label,
            )
            log(f"carried lane {label} dead; resume: {dead[label]}")
        if now_dead != reported:
            _dump(path, {"labels": sorted(now_dead)})

    def halt(self, reason: str) -> None:
        if reason.startswith("operator stop") and stopped_by_manager():
            reason = reason.replace("operator", "manager", 1)  # a restart: not an operator halt
        _dump(STATE / "HALT", {"reason": reason, "round": self.t.round, "at": time.time()})
        log(f"HALT: {reason}")
        news("halt", reason)
        operator = f". {OPERATOR_HALT}" if reason.startswith("operator stop") else ""
        tell_manager(f"halted: {reason}{operator}", self.herdr.run)
        self.herdr.notify(f"Round loop {NAMES['slug']} halted", reason[:200])

    def wait_until(self, route: Action) -> bool:
        """Wait for a named external cause to clear, obeying the stop controls; False = halted."""
        until = route.until or time.time()
        mins = max(0, int((until - time.time()) // 60))
        log(f"wait {mins} min for {route.cause}: {route.reason}")
        news("watchdog", f"Waiting {mins} min for {route.cause}, then diagnosing again"[:NOTE_MAX])
        # A cause wait with no wake path still ends on a new ruling or a closed item: an operator
        # answer must not sit unread for the rest of a long wait.
        wake = route.wake or {"path": "", "until": until, "since": time.time()}
        _dump(STATE / "wait.json", {"round": self.t.round, "until": until, "cause": route.cause,
                                    "reason": route.reason, "wake": wake})  # fmt: skip
        while time.time() < until:
            if (STATE / "STOP").exists():
                self.halt("operator stop")
                return False  # wait.json stays: a restart resumes the wait
            if stop_requested():
                self.halt("operator stop after round")
                return False
            if wake and (why := wake_reason(wake, time.time(), timed=False)):
                log(f"wait ended early: {why}")
                (STATE / "wait.json").unlink(missing_ok=True)
                return True
            time.sleep(min(self.cfg.poll_s, max(0.0, until - time.time())))
        (STATE / "wait.json").unlink(missing_ok=True)
        return True

    def resume_timed_wait(self, now: float) -> Action | None:
        """A restart during a timed wait between rounds waits out the rest of it."""
        saved = _load(STATE / "wait.json")
        if not saved or float(saved.get("until") or 0) <= now:
            (STATE / "wait.json").unlink(missing_ok=True)
            return None
        log(f"resumed the wait after round {saved.get('round')} for {saved.get('cause')}")
        return Action("wait", str(saved.get("reason", "")), cause=str(saved.get("cause", "")),
                      until=float(saved["until"]), wake=saved.get("wake"))  # fmt: skip

    def last_round(self) -> int:
        """The round number to continue from when nothing is adopted (0 on a first start)."""
        cur = _load(STATE / "current.json") or {}
        try:
            return int(cur.get("round") or 0)
        except (TypeError, ValueError):
            return 0

    def step_wait(self, now: float) -> bool:
        """Between a ``--wake-on`` round and the next: start it on the path, a ruling, a close or
        time; obey the stop controls meanwhile. False ends the supervisor."""
        assert self.wait is not None
        if (STATE / "STOP").exists():
            self.halt("operator stop")
            return False
        if stop_requested():
            self.halt("operator stop after round")
            return False
        why = wake_reason(self.wait, now)
        if not why:
            return True
        log(f"round {self.t.round}: wake: {why}")
        self.wait = None
        self.begin_round(self.t.round + 1)
        return True

    def resume_wait(self, now: float) -> bool:
        """A restart during a ``--wake-on`` wait keeps waiting instead of starting a round."""
        cur = _load(STATE / "current.json") or {}
        sentinel = read_sentinel(cur["round"]) if "round" in cur else None
        if not sentinel:
            return False
        goal_wait = bool(sentinel.get("goal")) and sentinel.get("outcome") == "wait"
        if not goal_wait and (not sentinel.get("wake_on") or sentinel.get("outcome") != "continue"):
            return False
        wait = wait_of(sentinel, now)
        if now >= wait["until"]:
            return False
        self.t = Tracker(round=cur["round"], started=cur.get("started", now), last_progress=now,
                         main_at_start=cur.get("main_at_start", ""))  # fmt: skip
        self.wait = wait
        log(f"resumed the wait after round {cur['round']} on {wait['path'] or 'the goal rows'}")
        return True

    def step(self) -> bool:
        """One poll; False ends the supervisor."""
        now = time.time()
        if self.wait is not None:
            return self.step_wait(now)
        if self.pending_round:
            if (STATE / "STOP").exists() or stop_requested(now):
                self.halt("operator stop")
                return False
            number, resume = self.pending_round
            self.begin_round(number, resume=resume)
            return True
        self.refresh_progress(now)
        self.check_dead_lanes(now)
        observation = self.observe(now)
        action = decide(self.cfg, self.t, observation)
        if self.startup_polls:
            self.startup_polls -= 1
            # A fallback CLI can accept the prompt then exit before doing any work.
            if action.kind == "recycle" and observation.status is None:
                if self.divert(now, now + max(self.cfg.limit_margin_s, 60), gone=True):
                    return True
        if action.kind == "wait" and action.cause == "planner-limit" and action.until:
            if self.divert(now, action.until):
                return True
        if action.kind != "wait" or action.reason != self.print_last:
            log(f"round {self.t.round}: {action.kind} {action.reason}")
            if action.kind == "wait" and action.reason.startswith("usage limit"):
                news("watchdog", f"Waiting on a {action.reason}")
            self.print_last = action.reason
        minutes = int((now - self.t.last_progress) // 60)
        if action.kind in ("nudge_silent", "nudge_progress"):
            quiet = int((now - newest_activity(self.session, self.t.started)) // 60)
            text = SILENT_NUDGE if action.kind == "nudge_silent" else PROGRESS_NUDGE
            rc, out = self.herdr.prompt(text.format(minutes=quiet or minutes, round=self.t.round))
            self.t.last_nudge = now
            if rc:  # not delivered is not the same as not answered: it does not spend a nudge
                self.t.undelivered += 1
                log(f"round {self.t.round}: nudge not delivered: {out[:200]}")
                news("watchdog", "A nudge did not reach the planner")
            else:
                self.t.nudges, self.t.undelivered = self.t.nudges + 1, 0
                news("watchdog", f"Nudged the planner: {action.kind.removeprefix('nudge_')}")
        elif action.kind == "resume":
            news("watchdog", "The usage limit should have reset; asked the planner to continue")
            agent = self.herdr.agent()
            if agent is not None and agent.get("agent_status") != "working":
                self.herdr.keys("esc")  # a limit notice can hold a chooser open
                time.sleep(2)
            self.herdr.prompt(LIMIT_RESUME.format(round=self.t.round))
            self.t.last_nudge = now
        elif action.kind == "deny":
            self.herdr.notify(
                f"Round loop {NAMES['slug']}: dialog timed out", f"round {self.t.round}"
            )
            news("watchdog", "An unanswered approval dialog was refused")
            self.herdr.keys("esc")
            time.sleep(2)
            self.herdr.prompt(DENIED_NUDGE)
            self.t.last_nudge = now
        elif action.kind == "halt":
            self.halt(action.reason)
            return False
        elif action.kind in ("next", "recycle", "halt_requested", "wait_requested"):
            if action.kind == "recycle":
                news("watchdog", f"Replaced the planner session: {action.reason}")
            sentinel = read_sentinel(self.t.round) if action.kind != "recycle" else None
            waits = sentinel and (sentinel.get("wake_on") or sentinel.get("goal"))
            wake = wait_of(sentinel, now) if waits else None
            self.end_session()
            self.audit_models(now)
            self.release_lanes(now)
            self.log_usage()
            self.check_version(now)
            sha = main_sha(self.herdr.run)
            breaker = after_round(
                self.cfg, self.t, recycled=action.kind == "recycle", main_sha=sha,
                waited=wake is not None and action.kind == "next", limited=self.t.had_limit,
                goal_wait=bool(wake and wake.get("goal")) and action.kind == "next",
            )  # fmt: skip
            route = between_rounds(self.cfg, self.t, action, breaker)
            if route.kind == "wait" and wake:
                route = dataclasses.replace(route, wake=wake)
            if route.kind == "halt":
                self.halt(route.reason)
                return False
            if stop_requested():
                self.halt("operator stop after round")
                return False
            if route.kind == "diagnose":
                news("watchdog", f"Next round diagnoses and reconciles: {route.reason}"[:NOTE_MAX])
            if route.kind == "wait" and not self.wait_until(route):
                return False
            if route.kind == "next" and wake:
                self.wait = wake
                log(f"round {self.t.round}: waiting on {wake['path'] or 'the goal rows'}, a ruling, or the deadline")
                return True
            time.sleep(self.cfg.gap_s)
            self.begin_round(self.t.round + 1)
        return True

    def run(self, *, allow_other: bool) -> None:
        self.pin_model()
        self.preflight(allow_other=allow_other)
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / "lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                sys.exit("refusing: another supervisor holds the lock")
            if not self.adopt() and not self.resume_wait(time.time()):
                self.t = Tracker(round=self.last_round())  # numbering continues after a restart
                waiting = self.resume_timed_wait(time.time())
                if waiting is not None and not self.wait_until(waiting):
                    return
                self.begin_round(self.t.round + 1)
            try:
                while True:
                    try:
                        if not self.step():
                            return
                    except Exception as exc:  # a probe hiccup must not orphan the round
                        self.tick_failed(exc, time.time())
                    time.sleep(self.cfg.poll_s)
            finally:
                if not (STATE / "HALT").exists():  # a halt has already told the manager
                    tell_manager("the supervisor run exited without a halt", self.herdr.run)


def stopped_by_manager() -> bool:
    """Only the manager's own stop flags are set (a restart); any operator flag takes precedence."""
    flags = [f for f in (STATE / "STOP", STATE / "STOP_AFTER_ROUND") if f.is_file()]
    return bool(flags) and all(f.read_text().strip() == "manager" for f in flags)


def stop_requested(now: float | None = None) -> bool:
    if (STATE / "STOP_AFTER_ROUND").exists():
        return True
    deadline = _load(STATE / "deadline.json")
    return deadline is not None and (now or time.time()) >= deadline["at"]


def parse_duration(text: str) -> int:
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?", text)
    if not match or not text:
        raise ValueError(f"not a duration like 8h or 90m: {text}")
    return int(match[1] or 0) * 3600 + int(match[2] or 0) * 60


def set_deadline(duration: str) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    _dump(STATE / "deadline.json", {"at": time.time() + parse_duration(duration)})


def news(kind: str, text: str, ref: str = "", **extra: str) -> None:
    cur = _load(STATE / "current.json") or {}
    entry = {"at": time.time(), "round": cur.get("round"), "kind": kind, "text": text, "ref": ref}
    entry.update(extra)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "news.jsonl").open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def read_news() -> list[dict[str, Any]]:
    try:
        lines = (STATE / "news.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):
            out.append(json.loads(line))
    return out


def _at(entry: dict[str, Any]) -> float | None:
    try:
        return float(entry["at"])
    except (KeyError, TypeError, ValueError):
        return None


def _newer(entry: dict[str, Any], than: float) -> bool:
    at = _at(entry)
    return at is not None and at > than


def ruling_ack() -> float:
    """Time of the newest ruling the planner has been shown."""
    try:
        return float((_load(STATE / "ruling_ack.json") or {}).get("at") or 0)
    except (TypeError, ValueError):
        return 0.0


def print_new_rulings() -> None:
    """Print each ``ruling`` newer than the planner's last acknowledgement, once."""
    fresh = [e for e in read_news() if e.get("kind") == "ruling" and _newer(e, ruling_ack())]
    for entry in fresh:
        print(f"RULING [{entry.get('ref', '')}]: {entry.get('text', '')}")
    if fresh:
        print("Carry out a ruling that stops, starts or re-orders work in this round.")
        _dump(STATE / "ruling_ack.json", {"at": max(_at(e) or 0.0 for e in fresh)})


def note(kind: str | None, text: str, ref: str, close: str, default: str = "", cls: str = "") -> int:
    """The dashboard channel; refuses anything that is not a TL;DR.

    ``ruling`` is the operator's or loop manager's kind: it reaches the planner through the next
    ``note`` call of any other kind, which prints every ruling the planner has not seen, and it
    wakes a round waiting with ``--wake-on``. An ``open`` needs the default the loop acts on if
    nobody answers, and is refused on a ref that already has a ruling. In a repo with a [goal] it
    also needs a class (``OPEN_CLASSES``): anything else is decided and recorded as a decision.
    """
    if close:
        news("closed", "", close)
        print_new_rulings()
        return 0
    if not kind or not text:
        print("note needs --kind and --text, or --close", file=sys.stderr)
        return 2
    if len(text) > NOTE_MAX:
        print(f"{len(text)} characters; shorten to {NOTE_MAX}, link the rest", file=sys.stderr)
        return 2
    if kind in ("open", "ruling") and not ref:
        print(f"--kind {kind} needs --ref, so it can be matched later", file=sys.stderr)
        return 2
    extra = {}
    if kind == "open":
        if not default:
            print(
                '--kind open needs --default "<what the loop does if unanswered>"; carry on with '
                "it unless the step is irreversible",
                file=sys.stderr,
            )
            return 2
        if any(e.get("kind") == "ruling" and e.get("ref") == ref for e in read_news()):
            print(f"{ref} already has a ruling; act on it instead of asking", file=sys.stderr)
            return 2
        if (cls or CONFIG.get("goal")) and cls not in OPEN_CLASSES:
            print(
                "--kind open needs --class epistemic|critical|goal (critical: irreversible, legal, "
                "spending, credentials, or only the operator can do it). Otherwise decide as "
                "recommended and record it: note --kind decision",
                file=sys.stderr,
            )
            return 2
        extra["default"] = default
        if cls:
            extra["class"] = cls
    news(kind, text, ref, **extra)
    if kind == "open":
        tell_manager(f"open item [{ref}] for the operator: {text} (default: {default})")
    if kind != "ruling":
        print_new_rulings()
    return 0


def main_path(handoff: str) -> dict[str, Any] | None:
    """The one line under HANDOFF.md's "## Main path" heading, parsed; None if absent or malformed."""
    section = re.search(r"^## Main path[ \t]*\n(.*?)(?=^## |\Z)", handoff, re.MULTILINE | re.DOTALL)
    if not section:
        return None
    body = re.sub(r"<!--.*?-->", "", section[1], flags=re.DOTALL)
    lines = [ln.strip().lstrip("-* ").strip() for ln in body.splitlines() if ln.strip()]
    match = MAIN_PATH_RE.fullmatch(lines[0]) if len(lines) == 1 else None
    if not match:
        return None
    return {
        "item": match["item"].strip(),
        "blocker": (match["blocker"] or "").strip(),
        "owner": match["owner"],
        "since": int(match["since"]),
    }


def track_main_path(round_no: int, path: dict[str, Any], herdr: Herdr) -> None:
    """Keep main_path.json; notify the operator once when the same blocker stands two rounds."""
    prev = _load(STATE / "main_path.json") or {}
    blocker = path["blocker"]
    same = bool(blocker) and prev.get("item") == path["item"] and prev.get("blocker") == blocker
    if same and prev.get("round") == round_no:  # a repeated complete of the same round
        return
    prior = prev.get("streak") if isinstance(prev.get("streak"), int) else 0
    streak = prior + 1 if same else (1 if blocker else 0)
    notified = bool(prev.get("notified")) if same else False
    if streak >= 2 and not notified:
        herdr.notify(
            f"Round loop {NAMES['slug']}: main path blocked 2 rounds",
            f"{path['item']}: blocked on {blocker}; owner {path['owner']}"[:200],
        )
        notified = True
    record = {"item": path["item"], "blocker": blocker, "owner": path["owner"]}
    _dump(
        STATE / "main_path.json",
        {**record, "streak": streak, "round": round_no, "notified": notified},
    )


def wait_of(sentinel: dict[str, Any], now: float) -> dict[str, Any]:
    """A ``--wake-on`` wait from a round's sentinel: the path, its time limit and its start."""
    try:
        until = float(sentinel.get("wake_until") or now)
    except (TypeError, ValueError):
        until = now
    since = _at(sentinel)
    if sentinel.get("goal"):  # a goal wait has no path and no time limit
        return {"path": "", "goal": sentinel["goal"], "until": math.inf,
                "since": now if since is None else since}  # fmt: skip
    return {
        "path": str(sentinel["wake_on"]),
        "until": until,
        "since": now if since is None else since,
    }


def wake_reason(wait: dict[str, Any], now: float, *, timed: bool = True) -> str:
    """Why a waiting loop starts its next round now, or "" to keep waiting.

    The wake path appeared, a ruling the planner has not seen arrived, an owed item was closed
    after the wait began, or (``timed``) the wait's time limit passed. A goal wait ends when this
    repo's goal rows or the goal file change.
    """
    if timed and now >= wait["until"]:
        return "the wait timed out"
    if wait["path"]:
        path = Path(wait["path"])
        path = path if path.is_absolute() else ROOT / path
        if path.exists():
            return f"{path} exists"
    events = read_news()
    if any(e.get("kind") == "ruling" and _newer(e, ruling_ack()) for e in events):
        return "an unseen ruling"
    if any(e.get("kind") == "closed" and _newer(e, wait["since"]) for e in events):
        return "an owed item was closed"
    if wait.get("goal"):
        try:
            if goal_signature() != wait["goal"]:
                return "the goal rows or the goal file changed"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            log(f"goal status unreadable during a goal wait: {exc}")
    return ""


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def _supervisor_alive() -> bool:
    return _held(STATE / "lock")


def _held(lock: Path) -> bool:
    try:
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    return False


def names_of(repo: Path) -> dict[str, str]:
    """Another checkout's Herdr names (``halt-all``)."""
    return repo_names(repo, loop_models.load_config(repo, for_controls=True))


def tell_halt(repo: Path, run: Run | None = None, *, after_round: bool = False) -> None:
    """An operator halt reaches the loop's manager and, unless it waits for the round to end, the
    round in progress: an agent would otherwise carry on merging and restarting (2027-01-01)."""
    run = run or Herdr().run
    tell_manager(OPERATOR_HALT + (" (after the current round)" if after_round else ""), run, root=repo)
    if not after_round:  # Herdr refuses when no planner is live: then nobody needs telling
        run(["herdr", "agent", "prompt", names_of(repo)["agent"], PLANNER_HALT], 30)


def halt_all(root: Path, after_round: bool = False, run: Run | None = None) -> int:
    """The fleet switch: `stop` (or `stop-after-round`) in every live supervisor under root/*.
    Each halts itself as on its own `stop` and leaves HALT, so none restarts before `clear-halt`;
    each loop's manager and round in progress are told at once (:func:`tell_halt`)."""
    flag = "STOP_AFTER_ROUND" if after_round else "STOP"
    states = sorted(lock.parent for lock in root.glob("*/.agent-runs/supervisor/lock"))
    live = [state for state in states if _held(state / "lock")]
    for state in live:
        (state / flag).write_text("")  # an operator halt, even over a manager's earlier stop
        print(f"{state.parents[1]}: {flag}")
        tell_halt(state.parents[1], run, after_round=after_round)
    when = " after their round" if after_round else ""
    print(f"{len(live)} of {len(states)} supervisors under {root} told to stop{when}")
    return 0


def open_items(events: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for event in events:
        if event["kind"] == "open":
            items[event["ref"]] = event
        elif event["kind"] == "closed":
            items.pop(event["ref"], None)
    return list(items.values())


def phase_of(*, halt: dict[str, Any] | None, alive: bool, stopping: bool) -> tuple[str, str]:
    if halt:
        return "HALTED", str(halt.get("reason", ""))
    if not alive:
        return "SUPERVISOR DOWN", "nothing is guarding the round"
    return ("STOPPING", "after this round") if stopping else ("RUNNING", "")


def _paint(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def _entry(event: dict[str, Any], now: float, width: int) -> list[str]:
    icon, code = ICONS[event["kind"]]
    head = f"{_age(now - event['at']):>6}  r{event.get('round') or '-':<3} "
    text = event["text"] + (f"  [{event['ref']}]" if event.get("ref") else "")
    body = textwrap.wrap(text, max(width - len(head) - 3, 20)) or [""]
    first = _paint(head, "2") + _paint(icon, code) + "  " + body[0]
    return [first, *(" " * (len(head) + 3) + line for line in body[1:])]


def render(view: dict[str, Any], width: int, rows: int, offset: int) -> list[str]:
    """Fixed status at the top; the news below scrolls. Pure, so it is testable."""
    now, events = view["now"], view["news"]
    phase, detail = view["phase"]
    code = {"RUNNING": "1;32", "STOPPING": "1;33"}.get(phase, "1;31")
    facts = [
        f"round {view['round'] or '-'}",
        _age(now - view["started"]) if view["started"] else "",
    ]
    stage = next((e["text"] for e in reversed(events) if e["kind"] == "stage"), "")
    if stage:
        facts.append(stage)
    if view["deadline"]:
        left = view["deadline"] - now
        facts.append(f"time limit in {_age(left)}" if left > 0 else "time limit reached")
    top = [
        _paint(f" {phase} ", code + ";7") + "  " + "  ·  ".join(f for f in facts if f),
    ]
    if detail:
        top.append(_paint(detail, "2"))
    rule = _paint("─" * width, "2")
    opens = open_items(events)
    top += [rule, _paint(f"OWED BY YOU ({len(opens)})", "1;35")]
    top += [line for item in opens[-5:] for line in _entry(item, now, width)] or [
        _paint("none", "2")
    ]
    lanes = "   ".join(f"{name} {state}" for name, state in view["lanes"]) or "none"
    top += [
        rule,
        _paint("LANES ", "1")
        + _paint(view.get("lanes_kind", "(agent state, not lane state)"), "2"),
    ]
    top += textwrap.wrap(lanes, width) or []
    top += [rule, _paint("NEWS ", "1") + _paint("newest first", "2")]
    feed = [
        line
        for event in reversed(events)
        if event["kind"] in FEED_KINDS
        for line in _entry(event, now, width)
    ]
    room = max(rows - len(top) - 1, 3)
    offset = min(offset, max(len(feed) - room, 0))
    shown = feed[offset : offset + room]
    keys = (
        f"j/k scroll ({offset + len(shown)}/{len(feed)})   s stop after round on/off   q quit view"
    )
    if view.get("paused"):
        keys = "paused while halted: any key refreshes   " + keys
    return [*top, *shown, *[""] * (room - len(shown)), _paint(keys, "2")]


def dead_lane_episodes(dead: set[str], reported: set[str]) -> tuple[list[str], set[str]]:
    """Lanes newly dead since the last check, and the set to remember for the next one."""
    return sorted(dead - reported), set(dead)


def _lanes_module() -> Any:
    """scripts/lanes.py, or None when it is absent or broken (it is an optional helper)."""
    try:
        spec = importlib.util.spec_from_file_location("lanes", LANES)
        if spec is None or spec.loader is None:
            raise ImportError(LANES)
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("lanes", mod)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001
        return None


def lane_states(herdr: Herdr) -> tuple[list[tuple[str, str]], str]:
    """Lane state from scripts/lanes.py records when present, else each lane agent's Herdr state."""
    try:
        mod = _lanes_module()
        rows = mod.status_rows(ROOT) if mod is not None else []
    except Exception:  # noqa: BLE001 - the dashboard must never die on an optional helper
        rows = []
    if rows:
        return [(str(r["label"]), str(r["state"])) for r in rows], "(lane state)"
    try:
        agents = [
            (a["name"], a.get("agent_status", "?"))
            for a in herdr.agents()
            if str(a.get("name", "")).startswith(LANE_PREFIX)
        ]
    except (RuntimeError, ValueError):
        agents = []
    return agents, "(agent state, not lane state)"


def gather_view(herdr: Herdr) -> dict[str, Any]:
    cur = _load(STATE / "current.json") or {}
    lanes, lanes_kind = lane_states(herdr)
    halt = _load(STATE / "HALT")
    return {
        "now": time.time(),
        "phase": phase_of(halt=halt, alive=_supervisor_alive(), stopping=stop_requested()),
        "round": cur.get("round"),
        "started": cur.get("started"),
        "deadline": (_load(STATE / "deadline.json") or {}).get("at"),
        "lanes": lanes,
        "lanes_kind": lanes_kind,
        "news": read_news(),
    }


def refresh_after(phase: str, quiet_s: float) -> float | None:
    """Seconds until the dashboard refreshes: 3 while the loop moves, 15 after a quiet minute, 60
    after ten. None while halted: only clear-halt changes that, so it waits for a key instead."""
    if phase == "HALTED":
        return None
    return 3.0 if quiet_s < 60 else 15.0 if quiet_s < 600 else 60.0


def view_signature(view: dict[str, Any]) -> tuple[Any, ...]:
    """What a refresh can show changing; the clock alone is not a change."""
    keys = ("phase", "round", "started", "deadline")
    return (*(view[k] for k in keys), len(view["news"]), tuple(view["lanes"]))


def watch() -> int:
    """The operator's dashboard; closing it never affects the loop."""
    herdr, offset, fd = Herdr(), 0, sys.stdin.fileno()
    seen: tuple[Any, ...] | None = None
    changed = time.time()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            view = gather_view(herdr)
            if (signature := view_signature(view)) != seen:
                seen, changed = signature, time.time()
            timeout = refresh_after(view["phase"][0], time.time() - changed)
            view["paused"] = timeout is None
            size = shutil.get_terminal_size()
            lines = render(view, size.columns, size.lines, offset)
            sys.stdout.write("\x1b[H\x1b[J" + "\n".join(lines))
            sys.stdout.flush()
            if not select.select([fd], [], [], timeout)[0]:
                continue
            changed = time.time()  # someone is looking: refresh fast again
            key = os.read(fd, 1).decode(errors="ignore")
            if key == "q":
                return 0
            if key == "j":
                offset += 3
            elif key == "k":
                offset = max(offset - 3, 0)
            elif key == "s":
                flag = STATE / "STOP_AFTER_ROUND"
                if flag.exists():
                    flag.unlink()
                else:
                    STATE.mkdir(parents=True, exist_ok=True)
                    flag.touch()
    finally:
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def up(run_args: Sequence[str], herdr: Herdr | None = None) -> int:
    """One command: a round-loop tab with the supervisor on top and the dashboard below."""
    herdr = herdr or Herdr()
    me = f"python3 {entry(SCRIPT)}"
    made = herdr._json(
        "tab", "create", *own_workspace(), "--cwd", str(ROOT), "--label", NAMES["loop_tab"],
        "--no-focus",
        "--env", f"ROUND_SUPERVISOR_ROOT={ROOT}",
    )  # fmt: skip
    top = made["root_pane"]["pane_id"]
    split = herdr._json(
        "pane", "split", top, "--direction", "down", "--ratio", "0.25", "--cwd", str(ROOT),
        "--env", f"ROUND_SUPERVISOR_ROOT={ROOT}", "--no-focus",
    )  # fmt: skip
    time.sleep(2)  # both shells must reach their prompts
    herdr.run(["herdr", "pane", "run", top, " ".join([me, "run", *run_args])], 30)
    herdr.run(["herdr", "pane", "run", split["pane"]["pane_id"], f"{me} watch"], 30)
    print(f"started in tab {made['tab']['tab_id']}")
    return 0


def complete(
    outcome: str,
    reason: str,
    run: Run = _run,
    *,
    cause: str = "",
    until: str = "",
    wake_on: str = "",
    wake_after: str = "",
) -> int:
    """Called by the orchestrator as its last action; refuses an unfinished handoff.

    ``wake_on``: the loop waits before the next round until that path exists, a ruling arrives,
    an owed item is closed or ``wake_after`` (default 90m) passes. With ``continue`` the waited
    round is not counted as a round without progress; with ``wait`` it ends the wait early.
    """
    if wake_after and not wake_on:
        print("--wake-after needs --wake-on", file=sys.stderr)
        return 2
    if wake_on and outcome == "halt":
        print("--wake-on applies to --outcome continue or wait", file=sys.stderr)
        return 2
    goal_wait = cause == GOAL_CAUSE and bool(CONFIG.get("goal"))  # else an ordinary wait cause
    if goal_wait and (outcome != "wait" or wake_on or until):
        print(f"--cause {GOAL_CAUSE} is --outcome wait, without --until or --wake-on", file=sys.stderr)
        return 2
    try:
        wait_s = parse_duration(wake_after or WAKE_AFTER_DEFAULT)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    cur = _load(STATE / "current.json")
    if cur is None:
        print("no supervised round is open", file=sys.stderr)
        return 2
    handoff = ROOT / "HANDOFF.md"
    if not handoff.exists() or handoff.stat().st_mtime < cur["started"]:
        print("HANDOFF.md was not written this round; run handoff first", file=sys.stderr)
        return 1
    rc, out = run(
        [sys.executable, str(entry("round.py")), "check-handoff", str(handoff)], 120
    )
    if rc:
        print(f"HANDOFF.md is invalid:\n{out}", file=sys.stderr)
        return 1
    if outcome == "halt" and not (cause and reason):
        print("--outcome halt needs --cause and --reason", file=sys.stderr)
        return 2
    if outcome == "wait" and not (cause and reason):
        print("--outcome wait needs --cause and --reason", file=sys.stderr)
        return 2
    path = main_path(handoff.read_text())
    if path is None:
        print(
            'HANDOFF.md needs one line under "## Main path": <item>: running | blocked on '
            "<cause> | owner: planner|manager|operator | since round N",
            file=sys.stderr,
        )
        return 1
    payload = {"round": cur["round"], "outcome": outcome, "reason": reason, "at": time.time()}
    if goal_wait:  # the next round starts when this changes (wake_reason)
        try:
            goal = CONFIG["goal"]
            rows = ledger.goal_rows(ledger.goal_section(CONFIG), ROOT)
            red = sorted(k for k, r in rows.items() if r.get("owner") == goal["repo"] and r.get("state") == "red")
            payload["goal"] = goal_signature(rows=rows)  # the same sample the red check saw
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            print(f"cannot read the goal status ({exc}); wait on another cause", file=sys.stderr)
            return 1
        if red:
            print(f"this repo owns red rows ({', '.join(red)}): assign --row {red[0]} instead of a "
                  "goal wait", file=sys.stderr)  # fmt: skip
            return 1
    if wake_on:
        payload["wake_on"] = wake_on
        payload["wake_until"] = payload["at"] + wait_s
    if cause:
        payload["cause"] = cause
    if until:
        try:
            stamp = datetime.datetime.fromisoformat(until.replace("Z", "+00:00"))
        except ValueError:
            print(f"--until is not an ISO time: {until}", file=sys.stderr)
            return 2
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.UTC)
        payload["until"] = stamp.timestamp()
    _dump(STATE / "complete.json", payload)
    track_main_path(cur["round"], path, Herdr(run))
    state = f"blocked on {path['blocker']}" if path["blocker"] else "running"
    news(
        "round",
        f"Round {cur['round']} complete"
        + (f": {outcome}, {reason}" if reason else "")
        + f"; main path {path['item']}: {state} (owner {path['owner']})",
    )
    tell_manager(f"round {cur['round']} complete ({outcome}){': ' + reason if reason else ''}", run)
    print(f"round {cur['round']} recorded complete ({outcome}); end your turn")
    return 0


def status() -> int:
    print("names:", NAMES)
    print("current:", _load(STATE / "current.json"))
    print("complete:", _load(STATE / "complete.json"))
    print("halt:", _load(STATE / "HALT"))
    for flag in ("STOP", "STOP_AFTER_ROUND"):
        print(f"{flag}:", (STATE / flag).exists())
    return 0


def dry_run(cfg: Config, planner: str = "", model: str = "") -> int:
    """Show the policy and the read-only preconditions; start and change nothing. Refuses what
    `run` refuses, without the note in the news."""
    planner = planner or str(CONFIG.get("supervisor", {}).get("planner", "claude"))
    model = model or str(CONFIG.get("supervisor", {}).get("planner_model", ""))
    try:
        model = loop_models.resolve(model_table(), planner, "planner", model)
        print(f"planner={planner} model={model}")
    except loop_models.ModelError as exc:
        print(f"planner={planner} REFUSED: {exc}")
        return 1
    print(f"root={ROOT}\nstate={STATE}\ntranscripts={PROJECT_LOGS} exists={PROJECT_LOGS.is_dir()}")
    print(f"config={dataclasses.asdict(cfg)}")
    print(f"unattended args={loop_models.unattended_args(planner, PERMISSION_MODE)}")
    agents = Herdr().agents()
    print("named agents:", [a.get("name") for a in agents if a.get("name")])
    holder = next((a for a in agents if a.get("name") == AGENT), None)
    print(f"names={NAMES}")
    print(
        f"name {AGENT} in use:", holder is not None, f"(cwd {holder.get('cwd')})" if holder else ""
    )
    print("HALT present:", (STATE / "HALT").exists())
    print("fingerprint ok:", fingerprint() is not None)
    first = ROUND_PROMPT.format(
        round=1, script=entry(SCRIPT), lane_prefix=LANE_PREFIX, lanes=entry("lanes.py")
    )
    first = goal_rules(first, CONFIG) + harness_rules(CONFIG)
    print("first prompt:\n" + first)
    return 0


# -- loop manager: one session at a time manages the loop; a new one takes over from the old one


def _my_pane() -> str:
    return os.environ.get("HERDR_PANE_ID", "")


def manager_take(herdr: Herdr | None = None, old_pane: str = "", now: float | None = None) -> int:
    """Make this pane the loop manager. The previous manager (owner.json, or ``old_pane``) is
    told to write its manager handoff and stop; it no longer has to answer for the takeover to
    hold, because commands from a replaced manager's pane are refused (:func:`replaced_here`)."""
    me, now = _my_pane(), now or time.time()
    if not me:
        print("run this inside the manager's Herdr pane (HERDR_PANE_ID is unset)", file=sys.stderr)
        return 2
    herdr = herdr or Herdr()
    try:
        by_pane = {str(a.get("pane_id")): a for a in herdr.agents()}
    except (RuntimeError, OSError, ValueError, KeyError):
        by_pane = {}
    folder = manager_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "owner.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two takeovers at once: the second replaces the first
        cur = manager_owner()
        prev = old_pane or str(cur.get("pane") or "")
        replaced = [r for r in cur.get("replaced", []) if r.get("pane") not in (me, prev)]
        if prev and prev != me:
            kind = cur.get("harness") if prev == cur.get("pane") else by_pane.get(prev, {}).get("agent")
            replaced.append({"pane": prev, "harness": kind or "", "at": now})
        mine = by_pane.get(me, {})
        session = mine.get("agent_session")
        record = {
            "pane": me, "harness": mine.get("agent") or "", "since": now, "taken_from": prev,
            "session": session.get("value", "") if isinstance(session, dict) else "",
            "replaced": replaced[-10:],
        }  # fmt: skip
        _dump(folder / "owner.json", record)
    if prev and prev != me:
        told = "is no longer running"
        if prev in by_pane:
            text = (
                f"Loop manager handover: pane {me} ({record['harness'] or 'agent'}) now manages this "
                "loop. Run the manager-handoff procedure (.agent/commands/manager-handoff.md), stop "
                "your recurring check and take no further action on the loop."
            )
            rc, out = herdr.run(["herdr", "agent", "prompt", prev, text], 60)
            told = "was told" if rc == 0 else f"could not be told ({out.strip()[:80]})"
        message = f"Loop manager: {record['harness'] or 'pane'} {me} took over from pane {prev}, which {told}"
        log(message)
        news("watchdog", message[:NOTE_MAX])
    handoff = folder / "HANDOFF.md"
    age = f"written {int((now - handoff.stat().st_mtime) // 60)} min ago" if handoff.is_file() else "none yet"
    print(f"you manage this loop (pane {me})" + (f", taken over from {prev}" if prev and prev != me else ""))
    print(f"manager handoff: {handoff} ({age})")
    # Shimmed projects may still have older local instructions.
    procedure = Path(__file__).resolve().parents[1] / ".agent/commands/loop-manager.md"
    print(f"Operator-directed .agent/models.toml changes: {procedure} (Changing model defaults)")
    with contextlib.suppress(loop_models.ModelError):  # invalid profiles must not block takeover
        for line in loop_models.consult_rules(loop_models.parse_table(CONFIG)):
            print(line)
    print("supervisor run:", "alive" if _held(STATE / "lock") else "not running")
    return status()


def tell_manager(event: str, run: Run = _run, root: Path | None = None) -> bool:
    """Prompt the loop manager's pane about a loop event, so the manager needs no timed check.

    Sent on round completion, pack updates, halts, ``open`` items and a ``run`` exiting without a halt.
    Herdr queues the prompt while the manager is busy; a failure is only logged. ``root``: another
    repo's loop (``halt-all``).
    """
    pane = manager_owner(root).get("pane")
    if not pane or pane == _my_pane():
        return False
    slug = (NAMES if root is None else names_of(root))["slug"]
    text = (
        f"Loop {slug}: {event}"[:400]
        + ". Handle it per the Standing watch in .agent/commands/loop-manager.md; set no timer."
    )
    rc, out = run(["herdr", "agent", "prompt", pane, text], 30)
    if rc:
        log(f"loop manager {pane} not told ({out.strip()[:160]}): {event[:160]}")
    return rc == 0


def manager_check() -> int:
    """Start of every recurring check: 0 while this pane manages the loop, else 3 (stop checking)."""
    me, owner = _my_pane(), manager_owner()
    if me and owner.get("pane") == me:
        print(f"you manage this loop (pane {me})")
        return 0
    gone = next((r for r in owner.get("replaced", []) if r.get("pane") == me), None)
    if gone:
        print(f"replaced by pane {owner.get('pane') or '(none)'}: stop your recurring check and end")
    elif owner.get("pane"):
        print(f"pane {owner['pane']} manages this loop; `manager take` to take over")
    else:
        print("no loop manager recorded; `manager take` to become it")
    return 3


def manager_release(now: float | None = None) -> int:
    """After a manager handoff: this pane stops managing the loop."""
    me, owner = _my_pane(), manager_owner()
    if not me or owner.get("pane") != me:
        print("this pane does not manage the loop; nothing to release")
        return 0
    replaced = [*owner.get("replaced", []), {"pane": me, "harness": owner.get("harness", ""),
                                             "at": now or time.time()}]  # fmt: skip
    _dump(manager_dir() / "owner.json", {"pane": "", "replaced": replaced[-10:]})
    print("released: this pane no longer manages the loop")
    return 0


def replaced_here(herdr: Herdr | None = None) -> str:
    """Why this pane may not steer the loop: a replaced manager's agent still runs in it, or ""."""
    me, owner = _my_pane(), manager_owner()
    if not me or owner.get("pane") == me:
        return ""
    if not any(r.get("pane") == me for r in owner.get("replaced", [])):
        return ""
    try:  # an operator's plain shell in that pane later is not refused
        if not any(a.get("pane_id") == me for a in (herdr or Herdr()).agents()):
            return ""
    except (RuntimeError, OSError, ValueError, KeyError):
        return ""
    return f"refusing: pane {me} was replaced as loop manager by {owner.get('pane') or 'another pane'}"


def with_overrides(cfg: Config, pairs: Sequence[str]) -> Config:
    """Apply KEY=INT overrides (shortened timers for a trial); unknown keys are an error."""
    changes = {key: int(value) for key, _, value in (pair.partition("=") for pair in pairs)}
    return dataclasses.replace(cfg, **changes)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--dry-run", action="store_true")
    run_p.add_argument("--allow-other", action="store_true")
    run_p.add_argument("--claude-arg", action="append", default=[])
    run_p.add_argument("--prompt-file", type=Path, help="trial only: replaces the round prompt")
    run_p.add_argument("--set", action="append", default=[], metavar="KEY=SECONDS")
    for name in ("status", "stop-after-round", "stop", "clear-halt", "watch"):
        sub.add_parser(name)
    sub.add_parser("stop-in").add_argument("duration")
    fleet_p = sub.add_parser("halt-all", help="stop every live supervisor under --root")
    fleet_p.add_argument("--root", type=Path, default=ROOT.parent, help="parent of the repos")
    fleet_p.add_argument("--after-round", action="store_true", help="let current rounds finish")
    up_p = sub.add_parser("up")
    up_p.add_argument("--for", dest="limit", help="finish the current round, then stop: 8h, 90m")
    up_p.add_argument("--prompt-file")
    up_p.add_argument("--allow-other", action="store_true")
    up_p.add_argument("--set", action="append", default=[], metavar="KEY=SECONDS")
    for command in (run_p, up_p):
        command.add_argument("--planner", choices=PLANNER_KINDS, default="")
        command.add_argument("--planner-model", default="")
        command.add_argument("--planner-effort", default="")
        command.add_argument("--planner-arg", action="append", default=[])
    note_p = sub.add_parser("note")
    note_p.add_argument("--kind", choices=NOTE_KINDS)
    note_p.add_argument("--text", default="")
    note_p.add_argument("--ref", default="")
    note_p.add_argument("--close", default="")
    note_p.add_argument("--default", default="", help="open: what the loop does if unanswered")
    note_p.add_argument("--class", dest="cls", default="", choices=("", *OPEN_CLASSES),
                        help="open: why only the operator can answer; required with a [goal]")
    mgr_p = sub.add_parser("manager", help="loop-manager takeover: take, check, release")
    mgr_p.add_argument("action", choices=("take", "check", "release"))
    mgr_p.add_argument("--from", dest="old_pane", default="", help="take: the previous manager's pane")
    done_p = sub.add_parser("complete")
    done_p.add_argument("--outcome", choices=("continue", "wait", "halt"), required=True)
    done_p.add_argument("--reason", default="")
    done_p.add_argument("--cause", default="", help="short cause code, e.g. executor-limit")
    done_p.add_argument("--until", default="", help="wait: ISO time the cause clears")
    done_p.add_argument("--wake-on", default="", help="wait for this path, a ruling or a close")
    done_p.add_argument("--wake-after", default="", help="--wake-on time limit (default 90m)")
    args = parser.parse_args(argv)

    if args.cmd == "manager":
        if args.action == "take":
            return manager_take(old_pane=args.old_pane)
        return manager_check() if args.action == "check" else manager_release()
    steering = ("up", "run", "stop", "stop-after-round", "stop-in", "clear-halt", "note", "halt-all")
    if args.cmd in steering and (why := replaced_here()):
        print(why, file=sys.stderr)
        return 3
    if args.cmd == "note":
        return note(args.kind, args.text, args.ref, args.close, args.default, args.cls)
    if args.cmd == "watch":
        return watch()
    if args.cmd == "halt-all":
        return halt_all(args.root, args.after_round)
    if args.cmd == "stop-in":
        set_deadline(args.duration)
        return 0
    if args.cmd == "up":
        sup = CONFIG.get("supervisor", {})
        named = loop_models.take_model(args.planner_arg)[0]
        settle_planner_model(  # refuse here, before the tabs: `run` would refuse out of sight
            args.planner or str(sup.get("planner", "claude")),
            args.planner_model or str(sup.get("planner_model", "")) or named,
        )
        if args.limit:
            set_deadline(args.limit)
        extra = [f"--set={item}" for item in args.set]
        extra += ["--allow-other"] if args.allow_other else []
        extra += [f"--planner={args.planner}"] if args.planner else []
        extra += [f"--planner-model={args.planner_model}"] if args.planner_model else []
        extra += [f"--planner-effort={args.planner_effort}"] if args.planner_effort else []
        extra += [f"--planner-arg={item}" for item in args.planner_arg]
        return up([*extra, *([f"--prompt-file={args.prompt_file}"] if args.prompt_file else [])])
    cfg = Config()
    if args.cmd == "run":
        cfg = with_overrides(cfg, args.set)
        if args.dry_run:
            named = loop_models.take_model((*args.claude_arg, *args.planner_arg))[0]
            return dry_run(cfg, args.planner, args.planner_model or named)
        prompt = args.prompt_file.read_text() if args.prompt_file else ROUND_PROMPT
        Supervisor(
            cfg,
            (*args.claude_arg, *args.planner_arg),
            prompt=prompt,
            planner=args.planner,
            planner_model=args.planner_model,
            planner_effort=args.planner_effort,
        ).run(allow_other=args.allow_other)
        return 0
    if args.cmd == "complete":
        return complete(
            args.outcome, args.reason, cause=args.cause, until=args.until,
            wake_on=args.wake_on, wake_after=args.wake_after,
        )  # fmt: skip
    if args.cmd == "status":
        return status()
    STATE.mkdir(parents=True, exist_ok=True)
    if args.cmd == "clear-halt":
        for name in ("HALT", "STOP", "STOP_AFTER_ROUND", "deadline.json"):
            (STATE / name).unlink(missing_ok=True)
        return 0
    # The manager's own stop (a restart) is marked as such; any other stop is an operator halt.
    by_manager = bool(_my_pane()) and manager_owner().get("pane") == _my_pane()
    flag = STATE / {"stop": "STOP", "stop-after-round": "STOP_AFTER_ROUND"}[args.cmd]
    if not by_manager:
        flag.write_text("")
    elif not flag.exists():  # a manager request never overwrites an operator one
        flag.write_text("manager\n")
    if args.cmd == "stop" and not by_manager:
        tell_halt(ROOT)
    return 0


if __name__ == "__main__":
    sys.exit(main())

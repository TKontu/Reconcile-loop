#!/usr/bin/env python3
"""Which model each role of the loop may run on: one table, used at launch and checked afterwards.

Optional add-on for round_supervisor.py and lanes.py; no phase depends on it. A CLI started without
a model takes the user's own default, whatever that is at the time, so the loop names one at every
launch. The table is ``[supervisor.models.<harness>]`` in .agent/models.toml when present,
otherwise in .agent/config.toml:

    [supervisor.models.claude]
    planner = "claude-opus-5-5"
    increment = ["claude-opus-5-5", "claude-sonnet-5-5"]   # the first is the default
    review = "claude-opus-5-5"     # optional; increment stands in. Reviews prefer another harness
    watch = ["claude-haiku-5-5", "claude-sonnet-5-5"]
    consult = "claude-fable-5-2"                           # deliberate questions only

With a table, a harness, role or model it does not list is refused. Without one, a launch must still
name its model. Claude sessions also get ``availableModels`` and denials through --settings: a lane
and its subagents can select no other model, and a planner reaches the consult model only by
starting the ``fable-consult`` agent, never as a model parameter. The other CLIs have no such limit
here: for them the named model is the rule. ``audit`` reads what really ran (Claude and Codex
transcripts; agy and opencode keep none this script reads).

    dispatch ROLE TASK [--builder HARNESS] | manager [--launch]
    show | run HARNESS [--role ROLE] [--model M] -- ARGS... | reviewer BUILDER | audit [--hours N]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("ROUND_SUPERVISOR_ROOT", Path(__file__).resolve().parents[1]))
INTERACTIVE = ("claude", "codex", "agy")
HARNESSES = (*INTERACTIVE, "opencode")
FALLBACKS = ("codex", "claude", "agy")  # OpenCode remains an explicit lane choice
# Only a harness explicitly set to "default" opts in. Consult models stay in protected config.
DEFAULTS = {
    "agy": ("gemini-4-neon-medium", "gemini-4-neon-medium", "gemini-helium-low"),
    "codex": ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-sol"),
    "claude": ("claude-opus-5-5", "claude-opus-5-5", "claude-haiku-5-5"),
}
ROLES = ("planner", "increment", "review", "watch")  # what the loop itself may launch
CONSULT = "consult"
CONSULT_AGENT = "fable-consult"
PLANNER_SUBAGENT = "planner subagent"  # the audit's label for them; "planner" is the main transcript
Table = dict[str, dict[str, list[str]]]


class ModelError(ValueError):
    """The launch names no model, or one the table does not allow; nothing was started."""


def parse_table(config: dict[str, Any]) -> Table:
    """The validated table; {} when the config has none. A wrong entry is an error."""
    section = config.get("supervisor", {})
    if not isinstance(section, dict):
        raise ModelError(f"[supervisor] must be a table, got {section!r}")
    raw = section.get("models", {})
    if not isinstance(raw, dict):
        raise ModelError(f"[supervisor] models must be a table, got {raw!r}")
    table: Table = {}
    for harness, roles in raw.items():
        where = f"[supervisor.models.{harness}]"
        if roles == "default" and harness in DEFAULTS:
            planner, worker, watch = DEFAULTS[harness]
            roles = {"manager": planner, "planner": planner, "increment": worker,
                     "review": planner, "watch": watch}
        if harness not in HARNESSES or not isinstance(roles, dict):
            raise ModelError(f"{where}: harness must be one of {', '.join(HARNESSES)}")
        table[harness] = {}
        for role, value in roles.items():
            names = [value] if isinstance(value, str) else value
            if role not in (*ROLES, "manager", CONSULT):
                raise ModelError(f"{where}: unknown role {role!r}")
            if (
                not isinstance(names, list)
                or not names
                or not all(isinstance(n, str) and n for n in names)
            ):
                raise ModelError(f"{where} {role}: give a model id or a list of them")
            if harness == "claude" and not all(n.startswith("claude-") for n in names):
                raise ModelError(f"{where} {role}: use full ids (claude-...), aliases move")
            table[harness][role] = names
        shared = set(table[harness].get(CONSULT, [])) & set(
            loop_models(table, harness) + table[harness].get("manager", [])
        )
        if shared:
            raise ModelError(
                f"{where}: {', '.join(sorted(shared))} is the consult model; no loop role"
            )
    return table


def unavailable_harnesses(root: Path) -> set[str]:
    limits = _state(root / ".agent-runs" / "supervisor" / "planner-limits.json")
    return {h for h, until in limits.items() if isinstance(until, (int, float)) and until > time.time()}


def manager_default(
    config: dict[str, Any], table: Table, unavailable: Iterable[str] = ()
) -> tuple[str, str]:
    sup = config.get("supervisor", {})
    planner = sup.get("planner", "claude")
    harness = sup.get("manager", planner)
    if harness not in INTERACTIVE:
        raise ModelError(f"manager must be one of {', '.join(INTERACTIVE)}")
    if harness in unavailable:
        for other in FALLBACKS:
            roles = table.get(other, {})
            if other not in unavailable and roles.keys() & {"manager", "planner"} and shutil.which(other):
                harness = other
                break
        else:
            raise ModelError("no available manager harness")
    if "manager" in table.get(harness, {}):
        return harness, resolve(table, harness, "manager")
    wanted = sup.get("planner_model", "") if harness == planner else ""
    return harness, resolve(table, harness, "planner", wanted)


def _with_defaults(config: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """Replace the entire role table so a removed harness cannot return as a reviewer."""
    sup = profile.get("supervisor")
    keys = {"planner", "manager", "planner_effort", "lane_harnesses", "models"}
    if set(profile) != {"supervisor"} or not isinstance(sup, dict) or set(sup) - keys:
        raise ModelError("only model choices under [supervisor] are allowed")
    planner, lanes = sup.get("planner"), sup.get("lane_harnesses")
    if planner not in INTERACTIVE:
        raise ModelError(f"planner must be one of {', '.join(INTERACTIVE)}")
    if not isinstance(lanes, list) or not lanes or any(h not in HARNESSES for h in lanes):
        raise ModelError("supply a nonempty lane_harnesses list of supported harnesses")
    effort = sup.get("planner_effort", "default")
    if not isinstance(effort, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", effort):
        raise ModelError("invalid planner_effort")
    base = parse_table(config)
    table = parse_table(profile)
    reserved = {m for roles in base.values() for m in roles.get(CONSULT, [])}
    for harness, roles in table.items():
        if harness not in INTERACTIVE and roles.keys() & {"manager", "planner"}:
            raise ModelError(f"{harness} supports pinned models in lanes only")
        if CONSULT in roles:
            raise ModelError("consult settings belong in config.toml")
        for names in roles.values():
            for name in names:
                # The round prompt can interpolate these IDs into a launcher command.
                if not re.fullmatch(r"\w[\w.:/@+#-]*", name, re.ASCII):
                    raise ModelError(f"invalid model id {name!r}")
                if name in reserved or re.search(r"fable|carbon-high|hydrogen", name, re.I):
                    raise ModelError(f"{name} cannot be a routine model")
        if consult := base.get(harness, {}).get(CONSULT):
            roles[CONSULT] = consult
    resolve(table, planner, "planner")
    for harness in lanes:
        resolve(table, harness, "increment")
    manager_default(profile, table)
    original = config.get("supervisor", {})
    controls = {k: v for k, v in original.items() if k not in keys and k != "planner_model"}
    return {**config, "supervisor": {**controls, **sup, "models": table}}


def _read_toml(path: Path) -> dict[str, Any] | None:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def load_config(root: Path, *, for_controls: bool = False) -> dict[str, Any]:
    """Keep stop and status usable on invalid input, but never fall back to old models."""
    path = root / ".agent" / "config.toml"
    config = None
    try:
        config = _read_toml(path)
        path = path.with_name("models.toml")
        if path.is_symlink():
            raise ModelError("expected a regular file")
        profile = _read_toml(path)
        if profile is None:
            return config or {}
        if config is None:
            raise ModelError("missing .agent/config.toml")
        return _with_defaults(config, profile)
    except (OSError, ValueError) as exc:
        if not for_controls:
            raise ModelError(f"{path}: {exc}") from exc
        settings = (config or {}).get("supervisor", {})
        if not isinstance(settings, dict):
            return {}
        settings.pop("models", None)
        return config or {}


def load_table(root: Path = ROOT) -> Table:
    return parse_table(load_config(root))


def loop_models(table: Table, harness: str) -> list[str]:
    """Every model the loop may use on this harness, without the consult one."""
    roles = table.get(harness, {})
    return list(dict.fromkeys(name for role in ROLES for name in roles.get(role, [])))


def _match(harness: str, wanted: str, allowed: Iterable[str]) -> str:
    """The listed id ``wanted`` stands for; a Claude alias (``opus``) matches its family."""
    for name in allowed:
        if wanted == name or (harness == "claude" and wanted in name.split("-")[1:2]):
            return name
    return ""


def resolve(table: Table, harness: str, role: str, wanted: str = "") -> str:
    """The model to launch with; raises instead of falling back to the CLI's own default."""
    roles = table.get(harness, {})
    allowed = roles.get(role) or (roles.get("increment", []) if role == "review" else [])
    if not table:
        if wanted:
            return wanted
        raise ModelError(
            f"name the model: the {harness} CLI would use the user's own default. Set {role} under "
            f"[supervisor.models.{harness}] in .agent/config.toml"
        )
    if not allowed:
        raise ModelError(
            f"no {role} model under [supervisor.models.{harness}] in .agent/config.toml"
        )
    found = _match(harness, wanted, allowed) if wanted else allowed[0]
    if not found:
        raise ModelError(
            f"{wanted} is not a {role} model for {harness}; allowed: {', '.join(allowed)}"
        )
    return found


def reviewer(table: Table, builder: str) -> tuple[str, str]:
    """(harness, model) to review work built on ``builder``: another harness when the table lists
    one, so a second model family checks the first, one with a ``review`` model before one with only
    ``increment``; else the builder's own. The model is "" when the table names none."""

    def model(harness: str) -> str:
        roles = table.get(harness, {})
        return (roles.get("review") or roles.get("increment") or [""])[0]

    others = [h for h in table if h != builder and model(h)]
    others.sort(key=lambda h: "review" not in table[h])
    harness = others[0] if others else builder
    return harness, model(harness)


def launch_args(table: Table, harness: str, model: str, role: str = "increment") -> list[str]:
    """The flags that pin a session to ``model`` (and Claude subagents to the loop's models)."""
    if harness == "codex":
        if role == "increment" and model == "gpt-6.2-sol":
            return ["-m", model, "-c", 'model_reasoning_effort="high"']
        # Keep low effort on existing profiles that explicitly pin Terra watches.
        if role in ("manager", "watch") and model in (*DEFAULTS["codex"], "gpt-6.1-terra"):
            return ["-m", model, "-c", 'model_reasoning_effort="low"']
    if harness != "claude":
        return ["--model" if harness == "agy" else "-m", model]
    args = ["--model", model]
    allowed = loop_models(table, harness)
    if role == "manager" and model not in allowed:
        allowed.append(model)
    if allowed:
        deny = [f"Agent({CONSULT_AGENT})"]
        if role in ("planner", "manager") and (consult := table[harness].get(CONSULT)):
            allowed += consult  # else the consult agent would silently run on the planner's model
            deny = [
                f"Agent(model:{m})" for name in consult for m in (name.split("-")[1], f"{name}*")
            ]
        settings = {"availableModels": allowed, "permissions": {"deny": deny}}
        args += ["--settings", json.dumps(settings, separators=(",", ":"))]
    return args


UNATTENDED = {  # one place: a planner and an agent lane both start this way, so neither waits on a
    "claude": ["--permission-mode", "auto"],  # dialog nobody answers; [supervisor] permission_mode
    "codex": ["--approve-for-me"],  # replaces Claude's mode
    "agy": ["--mode", "auto", "--dangerously-skip-permissions"],
    "opencode": ["--auto"],
}


# A review lane reads, builds and runs tests; it never needs every permission. agy starts it with
# this allow list instead of --dangerously-skip-permissions, which a Claude planner's auto mode
# refuses to launch ("Undermining Oversight"). agy matches a rule as a prefix of the whole command
# line: a trailing * never matches; a denied command is refused and the run goes on, but one not
# allowed ends a headless run with no output, so the allow list is broad. It guards against
# mistakes, not a determined agent: python3 or a chained command (`git log && ...`) runs anything.
# The hard limit is the token and keys the lane holds.
REVIEW_ALLOW = (
    "git", "gh", "rg", "grep", "egrep", "sed", "awk", "cat", "head", "tail", "wc", "ls", "find",
    "diff", "sort", "uniq", "cut", "tr", "jq", "file", "stat", "du", "tree", "echo", "printf", "pwd",
    "which", "env", "timeout", "nproc", "date", "test", "true", "cd", "realpath", "readlink", "basename", "dirname",
    "sha256sum", "python3", "python", "uv", "pytest", "ruff", "mypy", "cargo", "rustc", "npm",
    "npx", "node", "make", "cmake", "ctest", "go", "gq",
)  # fmt: skip  # env and timeout can wrap a denied command; reviews use them to read and to time-box
REVIEW_DENY = (  # what a reviewer must never do: write to GitHub or move a branch
    "gh pr merge", "gh pr comment", "gh pr review", "gh pr close", "gh pr edit", "gh pr ready",
    "gh pr create", "gh pr reopen", "gh pr update-branch", "gh pr revert", "gh pr lock",
    "gh pr unlock", "gh issue", "gh api", "gh release", "gh repo", "gh workflow", "gh run",
    "gh label", "gh secret", "gh variable", "gh gist", "gh cache", "gh ruleset", "git push",
    "git commit", "git merge", "git rebase", "git reset", "git checkout", "git switch",
    "git branch", "git tag", "git worktree", "git clean", "git stash", "git -C",
)  # fmt: skip
REVIEW_FLAGS = ("--dangerously-skip-permissions", "--mode", "--sandbox")


def review_settings(extra: Sequence[str] = ()) -> str:
    """agy --settings for a review lane: the allow list plus [supervisor] review_allow."""
    allow = [f"command({c})" for c in (*REVIEW_ALLOW, *extra)]
    deny = [f"command({c})" for c in REVIEW_DENY]
    return json.dumps({"permissions": {"allow": allow, "deny": deny}}, separators=(",", ":"))


def review_args(extra: Sequence[str] = ()) -> list[str]:
    """The permission flags of every agy review, whichever way it starts (run or a lane)."""
    return ["--mode", "accept-edits", "--settings", review_settings(extra)]


def review_allow(root: Path = ROOT) -> list[str]:
    """[supervisor] review_allow: more command prefixes a project's reviews need (e.g. a gate)."""
    try:
        config = tomllib.loads((root / ".agent" / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []
    extra = config.get("supervisor", {}).get("review_allow", [])
    return [extra] if isinstance(extra, str) else [str(c) for c in extra]


def unattended_args(harness: str, permission_mode: str = "") -> list[str]:
    """The flags that start this harness without approval dialogs."""
    args = list(UNATTENDED[harness])
    if harness == "claude" and permission_mode:
        args[1] = permission_mode
    return args


def permission_mode(root: Path = ROOT) -> str:
    """[supervisor] permission_mode for Claude sessions; auto when unset or unreadable."""
    try:
        config = tomllib.loads((root / ".agent" / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return "auto"
    return str(config.get("supervisor", {}).get("permission_mode") or "auto")


def _own_flags(args: Sequence[str]) -> list[str]:
    return list(args[: args.index("--")] if "--" in args else args)


def _settings(args: Sequence[str]) -> list[tuple[str, str]]:
    """Codex's ``-c key=value`` overrides among these arguments, however they are written."""
    flags, found = _own_flags(args), []
    for flag, following in zip(flags, [*flags, ""][1:], strict=True):
        if flag == "--config" or (flag.startswith("-c") and len(flag) == 2):
            text = following
        elif flag.startswith("--config=") or flag.startswith("-c"):
            text = flag.removeprefix("--config").removeprefix("-c").removeprefix("=")
        else:
            continue
        key, _, value = text.partition("=")
        found.append((key.strip(), value.strip(" \"'")))
    return found


def _named(harness: str, args: Sequence[str]) -> list[tuple[str, str]]:
    """``(flag, model)`` for every way these CLI arguments name a model."""
    flags, found = _own_flags(args), []
    for flag, following in zip(flags, [*flags, ""][1:], strict=True):
        key, _, value = flag.partition("=")
        if key in ("--model", "--fallback-model"):
            found.append((key, value or following))
        elif harness != "claude" and flag.startswith("-m"):
            found.append(("-m", flag[2:].lstrip("=") or following))
    if harness == "codex":
        found += [("-c model", value) for key, value in _settings(args) if key == "model"]
    return found


def command(
    table: Table, harness: str, role: str, wanted: str, args: Sequence[str],
    allow: Sequence[str] = (),
) -> list[str]:  # fmt: skip
    """The full command line for ``run``; the caller may not name a model or settings again.

    An agy review gets its permissions here (accept-edits and :func:`review_settings`), so the
    caller passes no permission flag.
    """
    clash = [flag for flag, _ in _named(harness, args)]
    clash += [a for a in _own_flags(args) if a.split("=", 1)[0] in ("--settings", "--profile")]
    if harness == "codex":
        clash += [a for a in _own_flags(args) if a.startswith("-p")]
        clash += ["-c profile" for key, _ in _settings(args) if key == "profile"]
    if clash:
        raise ModelError(f"{clash[0]}: give the model to `run --model`, before the --")
    review = harness == "agy" and role == "review"
    if review and (flags := [a for a in _own_flags(args) if a.split("=", 1)[0] in REVIEW_FLAGS]):
        raise ModelError(f"{flags[0]}: an agy review runs with its own allow list; drop the flag")
    pinned = launch_args(table, harness, resolve(table, harness, role, wanted), role)
    if review:
        pinned += review_args(allow)
    sub = 1 if harness in ("codex", "opencode") and args and args[0] in ("exec", "run") else 0
    return [harness, *args[:sub], *pinned, *args[sub:]]


# Only an actual terminal notice can replay a task. A test failure or discussion of limits cannot.
QUOTA = re.compile(
    r"^(?:error: |⚠\s*)?(?:you['’]ve (?:hit|reached) your "
    r"(?:(?:google ai ultra|claude(?: code)?|codex|weekly|session|5-hour|usage|quota) )+limit|"
    r"(?:5-hour )?(?:(?:individual|third-party|weekly) )?(?:quota (?:limit )?|usage limit )reached)"
    r"(?=$|\s*[.,:·∙]|\s+(?:resets?|try again)\b)",
    re.IGNORECASE,
)


def dispatch(
    config: dict[str, Any], role: str, task: str, *, builder: str = "",
    prefer: str = "", unavailable: Iterable[str] = (),
) -> int:
    """One portable headless task, sequential attempts in the same checkout, no shell or flag replay."""
    if not task.strip() or task.lstrip().startswith("-"):
        raise ModelError("supply a task starting with text")
    table = parse_table(config)
    sup = config.get("supervisor", {})
    preferred = sup.get("lane_harnesses") or list(table)
    order = list(dict.fromkeys((*preferred, *FALLBACKS)))
    if role == "review":
        if not builder:
            raise ModelError("review requires --builder HARNESS")
        order = sorted(table, key=lambda h: (h == builder, "review" not in table[h]))
    if role == "advice":
        first = prefer or sup.get("planner", "claude")
        order = sorted(FALLBACKS, key=lambda h: h != first)
    attempted = False
    for harness in order:
        if harness not in table or harness in unavailable or not shutil.which(harness):
            continue
        try:
            model = resolve(table, harness, "planner" if role == "advice" else role)
        except ModelError:
            continue
        if re.search("fable|carbon-high|hydrogen", model, re.I):
            continue
        line = {"codex": ["codex", "exec"], "opencode": ["opencode", "run"]}.get(harness, [harness])
        line += launch_args(table, harness, model, role)
        if role == "advice":
            line += {
                "codex": ["-c", 'model_reasoning_effort="high"', "--sandbox", "read-only"],
                "claude": ["--effort", "high", "--tools", ""],
                "agy": ["--effort", "high", "--mode", "plan"],
            }[harness]
        elif harness == "agy" and role in ("review", "watch"):
            line += review_args(review_allow())
        else:
            line += unattended_args(harness, sup.get("permission_mode", ""))
        prompt = task
        if attempted:
            prompt = ("Previous harness hit quota. Check existing work and results first. "
                      "Continue only unfinished steps, never repeat completed actions.\n" + task)
        line += ["-p" if harness in ("agy", "claude") else "--", prompt]
        print(f"{role} on {harness} ({model})", file=sys.stderr)
        done = subprocess.run(line, text=True, capture_output=True, check=False)
        if any(QUOTA.match(stream.strip().splitlines()[-1])
               for stream in (done.stderr, done.stdout) if stream.strip()):
            print(f"{harness} at quota", file=sys.stderr)
            attempted = True
            continue
        sys.stdout.write(done.stdout)
        sys.stderr.write(done.stderr)
        return done.returncode
    raise ModelError(f"no available {role} harness")


def take_model(extra: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    """A ``--model`` among the extra planner flags, and the other flags without it."""
    model, rest, flags = "", [], iter(extra)
    for flag in flags:
        if flag in ("--model", "-m"):
            model = next(flags, "")
        elif flag.startswith("--model="):
            model = flag.partition("=")[2]
        else:
            rest.append(flag)
    return model, tuple(rest)


def consult_rules(table: Table) -> list[str]:
    """The same per-call instruction reaches managers and planners using shared scripts."""
    lines = []
    if "gemini-4-carbon-high" in table.get("agy", {}).get(CONSULT, []):
        lines += [
            "- agy consultation only for a keystone design or judgment bottleneck.",
            '  agy --model gemini-4-carbon-high --mode plan -p "<reason and one advisory question>"',
        ]
    if "claude-fable-5-2" in table.get("claude", {}).get(CONSULT, []):
        lines += [
            "- Use the fable-consult agent only after failed diagnosis of a badly stuck task",
            "  or for a critical or epistemic question with broad downstream impact.",
            '  Call Agent(subagent_type="fable-consult", effort="high") with one bounded question.',
            "  If Fable is out of quota, use authorized Opus immediately.",
        ]
    if lines:
        lines += [
            "  Record the qualifying reason in one line. Consultations are advisory only,",
            "  never scheduled or used for routine planning, implementation, reviews or audits.",
        ]
    return lines


def prompt_rules(table: Table, python: str = "python3") -> list[str]:
    """Round-prompt lines naming the models lanes and subagents may use; none without a table."""
    if not table:
        return []
    lines = [
        "- Models by role (effective table from scripts/loop_models.py show). Name one in every lane",
        "  launch and in every Agent call whose agent type does not pin its own; the first is the",
        "  default.",
        "  increment: implementation and fixes; review: reviews (increment if unset). watch: CI",
        "  polling, lookups, small chores.",
        f'  For headless tasks use {python} scripts/loop_models.py dispatch <role> "<task>" in',
        "  the assigned checkout. It retries on quota. Pass --builder <harness> for review.",
        "  dispatch advice uses an ordinary planner at high effort. It cannot launch consult models.",
    ]
    lines += consult_rules(table)
    if any(reviewer(table, h)[0] != h for h in table if table[h].get("increment")):
        lines += [
            "  Cross-model review: review each lane's work on another harness than the one that",
            f"  built it ({python} scripts/loop_models.py reviewer <builder harness> names it).",
            f'  Use {python} scripts/loop_models.py dispatch review --builder <builder> "<task>".',
            f"  For a pinned review only: {python} scripts/loop_models.py run <harness> --role review -- <flags>",
            '  "<task>" > <verdict file>. agy: -p and no permission flag (it gets a read, build and',
            "  test allow list; no push, merge or PR comment); Claude and Codex: their usual print",
            "  and unattended flags (Codex: exec). If it cannot start or is refused,",
            "  review on the builder's family and record it: note --kind issue --text \"cross-model",
            '  review fell back: <why>" --ref <PR>.',
        ]
    for harness, roles in table.items():
        wanted = ("increment", "review", "watch")
        named = [f"{r}: {', '.join(roles[r])}" for r in wanted if roles.get(r)]
        if named:
            lines.append(f"  {harness} - {'; '.join(named)}")
    return lines


def claude_logs(cwd: Path) -> Path:
    """Claude Code's transcript directory for sessions started in ``cwd``."""
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def _recent(path: Path, since: float) -> bool:
    try:
        return path.stat().st_mtime >= since
    except OSError:
        return False


def _rows(path: Path, needle: str, since: float) -> Iterable[dict[str, Any]]:
    floor = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if needle not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and str(row.get("timestamp", "")) >= floor:
                    yield row
    except OSError:
        return


def _claude_use(path: Path, since: float) -> Counter[str]:
    used: Counter[str] = Counter()
    seen = set()
    for row in _rows(path, '"assistant"', since):
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, dict):
            continue
        model, reply = str(message.get("model") or ""), message.get("id")
        if not model or model.startswith("<") or reply in seen:  # one reply spans several rows
            continue
        seen.add(reply)
        used[model] += 1
    return used


def round_usage(harness: str, root: Path, session: str, since: float) -> dict[str, Any]:
    """A planner session's tokens since 'since': {"model", "tokens", "detail"}.

    Claude: the session's transcript and its subagents, each reply once at its final count. Codex:
    sessions whose working directory is root. Others keep no count the loop can read: None.
    """
    used: Counter[str] = Counter()
    if harness == "claude":
        own = claude_logs(root)
        replies: dict[Any, dict[str, Any]] = {}
        for path in [own / f"{session}.jsonl", *(own / session).rglob("*.jsonl")]:
            for row in _rows(path, '"usage"', since):
                message = row.get("message")
                if row.get("type") == "assistant" and isinstance(message, dict):
                    if isinstance(message.get("usage"), dict):
                        replies[message.get("id")] = message
        parts: Counter[str] = Counter()
        for message in replies.values():
            used[str(message.get("model") or "")] += 1
            for key, value in message["usage"].items():
                if key.endswith("_tokens") and isinstance(value, int):
                    parts[key] += value
        names = (("input_tokens", "in"), ("cache_creation_input_tokens", "cache write"),
                 ("cache_read_input_tokens", "cache read"), ("output_tokens", "out"))  # fmt: skip
        detail = ", ".join(f"{label} {parts[key]}" for key, label in names)
        return {"model": _top(used), "tokens": sum(parts.values()) if replies else None,
                "detail": detail}  # fmt: skip
    if harness == "codex":
        total = None
        for path in (Path.home() / ".codex" / "sessions").rglob("*.jsonl"):
            if not _recent(path, since):
                continue
            mine, last = False, None
            for row in _rows(path, '"', since):
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                if row.get("type") in ("session_meta", "turn_context"):
                    mine = mine or payload.get("cwd") == str(root)
                    if mine and payload.get("model"):
                        used[str(payload["model"])] += 1
                elif payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    last = (info.get("total_token_usage") or {}).get("total_tokens")
            if mine and isinstance(last, int):
                total = (total or 0) + last
        return {"model": _top(used), "tokens": total, "detail": "total_tokens"}
    return {"model": "", "tokens": None, "detail": f"{harness} keeps no token count the loop reads"}


def _top(used: Counter[str]) -> str:
    return next((m for m, _ in used.most_common() if m and not m.startswith("<")), "")


def _is_consult(path: Path) -> bool:
    """True for the transcript of a ``fable-consult`` subagent, by the type recorded beside it."""
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("agentType") == CONSULT_AGENT


def _listed(model: str, allowed: Iterable[str]) -> bool:
    return any(
        model == name or re.fullmatch(re.escape(name) + r"-\d{8}", model) for name in allowed
    )


def audit(
    table: Table,
    since: float,
    *,
    lanes: Iterable[Path] = (),
    root: Path | None = None,
    session: str = "",
) -> list[tuple[str, str, int]]:
    """``(model, where, replies)`` for loop sessions that ran on a model no loop role lists.

    ``lanes`` are lane worktrees. In the main checkout only the planner's ``session`` and its
    subagents are read, each under its own label: the operator's and the manager's own sessions are
    theirs to choose. The planner's ``fable-consult`` agents are deliberate, so the consult model is
    not reported there.
    """
    where = {str(path): path.name for path in lanes}
    files = [
        (f, name) for cwd, name in where.items() for f in claude_logs(Path(cwd)).rglob("*.jsonl")
    ]
    if root is not None and session:
        own = claude_logs(root)
        files.append((own / f"{session}.jsonl", "planner"))
        files += [(f, PLANNER_SUBAGENT) for f in (own / session).rglob("*.jsonl")]
    found: Counter[tuple[str, str]] = Counter()
    if allowed := loop_models(table, "claude"):
        consult = table["claude"].get(CONSULT, [])
        for path, name in files:
            if _recent(path, since):
                extra = consult if name == PLANNER_SUBAGENT and _is_consult(path) else []
                for model, count in _claude_use(path, since).items():
                    if not _listed(model, [*allowed, *extra]):
                        found[model, name] += count
    if allowed := loop_models(table, "codex"):
        for path in (Path.home() / ".codex" / "sessions").rglob("*.jsonl"):
            if not _recent(path, since):
                continue
            for row in _rows(path, '"turn_context"', since):
                turn = row.get("payload")
                if row.get("type") != "turn_context" or not isinstance(turn, dict):
                    continue
                lane, model = where.get(str(turn.get("cwd"))), str(turn.get("model") or "")
                if lane and model and model not in allowed:
                    found[model, lane] += 1
    return sorted((model, name, count) for (model, name), count in found.items())


def lane_paths(root: Path) -> list[Path]:
    """Every registered worktree of the repository except the main checkout and ``root``."""
    done = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    paths = [Path(ln[9:]) for ln in done.stdout.splitlines() if ln.startswith("worktree ")]
    return [
        p for p in paths[1:] if p.resolve() != root.resolve()
    ]  # git lists the main checkout first


def _state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def seen_lanes(state: Path, root: Path) -> list[Path]:
    """The lanes of now and those ``track_lanes`` noted; a cleanup removes them before the audit."""
    noted = _state(state).get("lanes")
    old = [p for p in noted if isinstance(p, str)] if isinstance(noted, list) else []
    return [Path(p) for p in sorted({*old, *map(str, lane_paths(root))})]


def track_lanes(state: Path, root: Path) -> None:
    """Note the lanes of now in the audit's state file; a failure never stops the loop."""
    try:
        lanes = [str(path) for path in seen_lanes(state, root)]
        old = _state(state)
        if lanes != old.get("lanes"):
            fresh = state.with_name(state.name + ".tmp")
            fresh.write_text(json.dumps({**old, "lanes": lanes}), encoding="utf-8")
            fresh.replace(state)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        return


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("show", help="print the table")
    manager = sub.add_parser("manager", help="print the manager harness and model")
    manager.add_argument("--launch", action="store_true", help="open the interactive CLI on that model")
    run_p = sub.add_parser("run", help="start a CLI pinned to the role's model")
    run_p.add_argument("harness", choices=HARNESSES)
    run_p.add_argument("--role", choices=ROLES, default="increment")
    run_p.add_argument("--model", default="")
    route = sub.add_parser("dispatch", help="run a portable headless task with quota failover")
    route.add_argument("role", choices=("increment", "review", "watch", "advice"))
    route.add_argument("task")
    route.add_argument("--builder", choices=HARNESSES, default="")
    route.add_argument("--prefer", choices=INTERACTIVE, default="", help="first advisor")
    review_p = sub.add_parser("reviewer", help="the harness and model to review BUILDER's work")
    review_p.add_argument("builder", choices=HARNESSES)
    audit_p = sub.add_parser("audit", help="models lane worktrees really ran on, outside the table")
    audit_p.add_argument("--hours", type=float, default=24.0)
    own = list(sys.argv[1:] if argv is None else argv)
    cut = own.index("--") if "--" in own else len(own)  # what follows is for the CLI, unread
    own, passed = own[:cut], own[cut + 1 :]
    args = parser.parse_args(own)
    if passed and args.action != "run":
        parser.error("only `run` takes arguments after --")
    try:
        if args.action == "dispatch":
            return dispatch(load_config(ROOT), args.role, args.task, builder=args.builder, prefer=args.prefer,
                            unavailable=unavailable_harnesses(ROOT))
        if args.action == "manager":
            config = load_config(ROOT)
            table = parse_table(config)
            harness, model = manager_default(config, table, unavailable_harnesses(ROOT) if args.launch else ())
            if args.launch:
                os.execvp(harness, [harness, *launch_args(table, harness, model, "manager")])
            print(harness, model)
            return 0
        table = load_table()
        if args.action == "show":
            for harness, roles in table.items():
                for role, names in roles.items():
                    print(f"{harness} {role}: {', '.join(names)}")
            return 0 if table else print("no [supervisor.models] table") or 1
        if args.action == "reviewer":
            limited = unavailable_harnesses(ROOT)
            harness, model = reviewer({h: r for h, r in table.items() if h not in limited}, args.builder)
            if not model:
                raise ModelError("no review or increment model in [supervisor.models]")
            print(harness, model)
            return 0
        if args.action == "run":
            line = command(table, args.harness, args.role, args.model, passed, review_allow())
            os.execvp(line[0], line)
        since = time.time() - args.hours * 3600
        bad = [f"{m} x{n} in {w}" for m, w, n in audit(table, since, lanes=lane_paths(ROOT))]
    except (ModelError, OSError) as exc:
        print(f"loop_models.py: {exc}", file=sys.stderr)
        return 1
    print("\n".join(bad) or "ok")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

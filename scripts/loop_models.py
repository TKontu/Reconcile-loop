#!/usr/bin/env python3
"""Which model each role of the loop may run on: one table, used at launch and checked afterwards.

Optional add-on for round_supervisor.py and lanes.py; no phase depends on it. A CLI started without
a model takes the user's own default, whatever that is at the time, so the loop names one at every
launch. The table is ``[supervisor.models.<harness>]`` in .agent/config.toml:

    [supervisor.models.claude]
    planner = "claude-opus-5-5"
    increment = ["claude-opus-5-5", "claude-sonnet-5-5"]   # the first is the default
    watch = ["claude-haiku-5-5", "claude-sonnet-5-5"]
    consult = "claude-fable-5-2"                           # deliberate questions only

With a table, a harness, role or model it does not list is refused. Without one, a launch must still
name its model. Claude sessions also get ``availableModels`` and denials through --settings: a lane
and its subagents can select no other model, and a planner reaches the consult model only by
starting the ``fable-consult`` agent, never as a model parameter. The other CLIs have no such limit
here: for them the named model is the rule. ``audit`` reads what really ran (Claude and Codex
transcripts; agy and opencode keep none this script reads).

    show | run HARNESS [--role ROLE] [--model M] -- ARGS... | check SCRIPT... | audit [--hours N]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("ROUND_SUPERVISOR_ROOT", Path(__file__).resolve().parents[1]))
HARNESSES = ("claude", "codex", "agy", "opencode")
ROLES = ("planner", "increment", "watch")  # what the loop itself may launch
CONSULT = "consult"
CONSULT_AGENT = "fable-consult"
Table = dict[str, dict[str, list[str]]]


class ModelError(ValueError):
    """The launch names no model, or one the table does not allow; nothing was started."""


def parse_table(config: dict[str, Any]) -> Table:
    """The validated table; {} when the config has none. A wrong entry is an error."""
    raw = (config.get("supervisor") or {}).get("models") or {}
    table: Table = {}
    for harness, roles in raw.items():
        where = f"[supervisor.models.{harness}]"
        if harness not in HARNESSES or not isinstance(roles, dict):
            raise ModelError(f"{where}: harness must be one of {', '.join(HARNESSES)}")
        table[harness] = {}
        for role, value in roles.items():
            names = [value] if isinstance(value, str) else value
            if role not in (*ROLES, CONSULT):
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
        shared = set(table[harness].get(CONSULT, [])) & set(loop_models(table, harness))
        if shared:
            raise ModelError(
                f"{where}: {', '.join(sorted(shared))} is the consult model; no loop role"
            )
    return table


def load_table(root: Path = ROOT) -> Table:
    path = root / ".agent" / "config.toml"
    if not path.exists():
        return {}
    try:
        return parse_table(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ModelError(f"{path} cannot be read: {exc}") from exc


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
    allowed = table.get(harness, {}).get(role, [])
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


def launch_args(table: Table, harness: str, model: str, role: str = "increment") -> list[str]:
    """The flags that pin a session to ``model`` (and Claude subagents to the loop's models)."""
    if harness != "claude":
        return ["--model" if harness == "agy" else "-m", model]
    args = ["--model", model]
    if allowed := loop_models(table, harness):
        deny = [f"Agent({CONSULT_AGENT})"]
        if role == "planner" and (consult := table[harness].get(CONSULT)):
            allowed += consult  # else the consult agent would silently run on the planner's model
            deny = [
                f"Agent(model:{m})" for name in consult for m in (name.split("-")[1], f"{name}*")
            ]
        settings = {"availableModels": allowed, "permissions": {"deny": deny}}
        args += ["--settings", json.dumps(settings, separators=(",", ":"))]
    return args


def _own_flags(args: Sequence[str]) -> list[str]:
    return list(args[: args.index("--")] if "--" in args else args)


def _named(harness: str, args: Sequence[str]) -> list[tuple[str, str]]:
    """``(flag, model)`` for every way these CLI arguments name a model."""
    flags, found = _own_flags(args), []
    for flag, following in zip(flags, [*flags[1:], ""], strict=True):
        key, _, value = flag.partition("=")
        if key in ("--model", "--fallback-model"):
            found.append((key, value or following))
        elif harness != "claude" and flag.startswith("-m"):
            found.append(("-m", flag[2:].lstrip("=") or following))
        elif harness == "codex" and (flag in ("-c", "--config") or key == "--config"):
            setting, _, model = (value or following).partition("=")
            if setting == "model":
                found.append((f"{key} model", model.strip("\"'")))
    return found


def command(table: Table, harness: str, role: str, wanted: str, args: Sequence[str]) -> list[str]:
    """The full command line for ``run``; the caller may not name a model or settings again."""
    taken = {"--settings", "--profile"} | ({"-p"} if harness == "codex" else set())
    clash = [flag for flag, _ in _named(harness, args)]
    clash += [a for a in _own_flags(args) if a.split("=", 1)[0] in taken]
    if clash:
        raise ModelError(f"{clash[0]}: give the model to `run --model`, before the --")
    pinned = launch_args(table, harness, resolve(table, harness, role, wanted), role)
    sub = 1 if harness in ("codex", "opencode") and args and args[0] in ("exec", "run") else 0
    return [harness, *args[:sub], *pinned, *args[sub:]]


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


def planner_flags(table: Table, harness: str, extra: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    """The planner's model and its extra flags; a ``--model`` among them is checked and pinned."""
    wanted, rest = take_model(extra)
    model = resolve(table, harness, "planner", wanted)
    return model, (*rest, *launch_args(table, harness, model, "planner"))


def prompt_rules(table: Table, python: str = "python3") -> list[str]:
    """Round-prompt lines naming the models lanes and subagents may use; none without a table."""
    if not table:
        return []
    lines = [
        "- Models by role ([supervisor.models] in .agent/config.toml). Name one in every lane",
        "  launch and in every Agent call whose agent type does not pin its own; the first is the",
        "  default.",
        "  increment: implementation, fixes and reviews. watch: CI polling, lookups, small chores.",
        f"  Start headless lanes with {python} scripts/loop_models.py run <harness> --role <role>",
        "  -- <flags>. No other model in a lane, subagent or script.",
    ]
    if table.get("claude", {}).get(CONSULT):
        lines += [
            "  The fable-consult agent is for one bounded question, never scheduled and never for",
            "  planning, reviews or audits: only when a normal diagnosis has failed and the loop",
            "  is badly stuck, or for an epistemic or critical open question that affects much of",
            "  the project downstream. Record which case and why in one line. If its limit is",
            "  out, use the default model instead of waiting.",
        ]
    for harness, roles in table.items():
        named = [f"{r}: {', '.join(roles[r])}" for r in ("increment", "watch") if roles.get(r)]
        if named:
            lines.append(f"  {harness} - {'; '.join(named)}")
    return lines


_PIECE = re.compile(
    r"(?P<one>'[^'\n]*'|'[^']*')|(?P<two>\"(?:\\.|[^\"\\])*\")|(?P<sub>\$\([^()]*\))|(?P<esc>\\.)"
    r"|(?P<gap>[ \t\r]+|\d*[<>]+&\d*-?)|(?P<file>\d*(?:>>?|<{1,3})(?!\()|&>>?)"
    r"|(?P<end>[;&|()`\n]+|(?<!\S)\#[^\n]*)|(?P<raw>[^\s;&|()`'\"\\$<>\d]+|.)",
    re.S,
)
_HEREDOC = re.compile(
    r"^([^\n]*(?<!<)<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\2[^\n]*\n)(.*?)^\t*\3$", re.S | re.M
)
_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time", "exec"}
_KEYWORDS |= {"command", "nohup", "setsid", "-f"}
_WRAPPERS = {"env", "nice", "ionice", "stdbuf", "timeout", "sudo", "xargs", "flock", "uv", "gq"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_NO_SESSION = {"--version", "-V", "-v", "--help", "-h", "help", "mcp", "login", "logout", "auth"}
_NO_SESSION |= {
    "update",
    "upgrade",
    "doctor",
    "config",
    "plugin",
    "models",
    "completion",
    "features",
}
_MANY = re.compile(r"\$[@*]|\$\{[^}]*\[[@*]\]|^\$(?!\()")  # may hold flags, unlike "$TASK"


def _commands(text: str) -> tuple[list[list[tuple[str, str]]], list[str]]:
    """A shell text's commands as ``(unquoted, written)`` words, and its ``$(...)`` contents."""
    commands: list[list[tuple[str, str]]] = [[]]
    text = text.replace("\\\n", " ")
    inner = [  # a generated script, or one fed to a shell; other here-documents are data
        doc[4] for doc in _HEREDOC.finditer(text) if re.search(r"\.sh\b|\b(?:ba|z|da)?sh\b", doc[1])
    ]
    plain = written = ""
    target = False  # the next word is a redirection's file, not an argument
    for piece in _PIECE.finditer(_HEREDOC.sub(r"\1", text) + "\n"):
        kind, raw = piece.lastgroup, piece[0]
        if kind in ("gap", "file", "end"):
            if written:
                if not target:
                    commands[-1].append((plain, written))
                target = False
            plain = written = ""
            target = kind == "file" or (target and kind == "gap")
            if kind == "end":
                commands.append([])
            continue
        if kind in ("two", "sub"):
            inner += re.findall(r"\$\(([^()]*)\)", raw)
        written += raw
        if kind in ("one", "two"):
            raw = raw[1:-1]
        plain += raw[1:] if kind == "esc" else raw
    return [words for words in commands if words], inner


def script_problems(text: str, table: Table) -> list[str]:
    """Commands of a lane's launcher that start an agent on no model, or on one the loop may not
    use. Flags held in a shell variable, and programs that start an agent themselves, pass here;
    ``audit`` sees what ran."""
    commands, inner = _commands(text)
    problems = []
    for words in commands:
        while words and (words[0][0] in _KEYWORDS or re.match(r"\w+=", words[0][1])):
            words = words[1:]
        names = [Path(plain).name for plain, _ in words]
        if names and names[0] in _WRAPPERS:
            known = {*HARNESSES, *_SHELLS, "loop_models.py"}
            start = next((i for i, name in enumerate(names) if name in known), len(names))
            words, names = words[start:], names[start:]
        if not names:
            continue
        if names[0] in _SHELLS:
            at = next((i for i, n in enumerate(names) if re.fullmatch(r"-[a-z]*c[a-z]*", n)), None)
            inner += [plain for plain, _ in words[at + 1 : at + 2]] if at is not None else []
        elif names[0] == "eval":
            inner.append(" ".join(plain for plain, _ in words[1:]))
        if names[0] not in HARNESSES or (len(words) > 1 and words[1][0] in _NO_SESSION):
            continue
        harness, shown = names[0], " ".join(written for _, written in words)[:100]
        named = _named(harness, [plain for plain, _ in words[1:]])
        if not any(flag != "--fallback-model" for flag, _ in named):
            if not any(_MANY.search(written) for _, written in words[1:]):
                problems.append(f"names no model: {shown}")
            continue
        for _, model in named:
            if (
                "$" not in model
                and table
                and not _match(harness, model, loop_models(table, harness))
            ):
                problems.append(f"{model} is not a loop model for {harness}: {shown}")
                break
    return problems + [problem for part in inner for problem in script_problems(part, table)]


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
    subagents are read: the operator's and the manager's own sessions are theirs to choose. The
    planner's ``fable-consult`` agents are deliberate, so the consult model is not reported there.
    """
    where = {str(path): path.name for path in lanes}
    files = [
        (f, name) for cwd, name in where.items() for f in claude_logs(Path(cwd)).rglob("*.jsonl")
    ]
    if root is not None and session:
        own = claude_logs(root)
        files += [
            (f, "planner") for f in [own / f"{session}.jsonl", *(own / session).rglob("*.jsonl")]
        ]
    found: Counter[tuple[str, str]] = Counter()
    if allowed := loop_models(table, "claude"):
        consult = table["claude"].get(CONSULT, [])
        for path, name in files:
            if _recent(path, since):
                extra = consult if name == "planner" and _is_consult(path) else []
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
    return [path for path in paths[1:] if path != root]  # git lists the main checkout first


def _state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def seen_lanes(state: Path, root: Path) -> list[Path]:
    """The lanes of now and those ``track_lanes`` noted; a cleanup removes them before the audit."""
    noted = _state(state).get("lanes")
    now = [str(path) for path in lane_paths(root)]
    return [Path(p) for p in sorted({*(noted if isinstance(noted, list) else []), *now})]


def track_lanes(state: Path, root: Path) -> None:
    """Note the lanes of now in the audit's state file; a failure never stops the loop."""
    try:
        lanes = [str(path) for path in seen_lanes(state, root)]
        old = _state(state)
        if lanes != old.get("lanes"):
            fresh = state.with_name(state.name + ".tmp")
            fresh.write_text(json.dumps({**old, "lanes": lanes}), encoding="utf-8")
            fresh.replace(state)
    except (OSError, subprocess.SubprocessError):
        return


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("show", help="print the table")
    run_p = sub.add_parser("run", help="start a CLI pinned to the role's model")
    run_p.add_argument("harness", choices=HARNESSES)
    run_p.add_argument("--role", choices=ROLES, default="increment")
    run_p.add_argument("--model", default="")
    check_p = sub.add_parser("check", help="check launcher scripts for unnamed or unlisted models")
    check_p.add_argument("script", type=Path, nargs="+")
    audit_p = sub.add_parser("audit", help="models lane worktrees really ran on, outside the table")
    audit_p.add_argument("--hours", type=float, default=24.0)
    own = list(sys.argv[1:] if argv is None else argv)
    cut = own.index("--") if "--" in own else len(own)  # what follows is for the CLI, unread
    own, passed = own[:cut], own[cut + 1 :]
    args = parser.parse_args(own)
    if passed and args.action != "run":
        parser.error("only `run` takes arguments after --")
    try:
        table = load_table()
        if args.action == "show":
            for harness, roles in table.items():
                for role, names in roles.items():
                    print(f"{harness} {role}: {', '.join(names)}")
            return 0 if table else print("no [supervisor.models] table") or 1
        if args.action == "run":
            line = command(table, args.harness, args.role, args.model, passed)
            os.execvp(line[0], line)
        if args.action == "check":
            bad = [f"{p}: {x}" for p in args.script for x in script_problems(p.read_text(), table)]
        else:
            since = time.time() - args.hours * 3600
            bad = [f"{m} x{n} in {w}" for m, w, n in audit(table, since, lanes=lane_paths(ROOT))]
    except (ModelError, OSError) as exc:
        print(f"loop_models.py: {exc}", file=sys.stderr)
        return 1
    print("\n".join(bad) or "ok")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

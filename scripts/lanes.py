#!/usr/bin/env python3
"""Live lanes for the optional round supervisor: start, probe and release them by rule.

Optional add-on: the core workflow never depends on it. Needs POSIX, Herdr (or ``setsid`` for a
command lane outside Herdr), git and an authenticated ``gh``. See .agent/supervisor.md.

A lane whose work outlasts the round must not be a child of the orchestrator's session: its
subagents and background commands end with it. ``start`` opens Herdr tab ``live-<repo>-<lane>``
in the supervisor's own workspace (cwd = the lane worktree) and either starts a named Herdr agent
there (``--agent KIND``) or runs a generated wrapper around a launcher script (``--cmd SCRIPT``).
The wrapper writes ``runner.pid``, appends output to ``runner.log`` and, when the launcher returns,
writes its exit code and time to ``runner.rc``. Outside Herdr a command lane runs under
``setsid -f nohup``. The record lives in ``.agent-runs/lanes/<lane>/lane.json``.

``status`` probes each record: ``running``, ``done`` (rc 0; write-up owed), ``recorded`` (written
up, set by ``recorded``), ``blocked`` (non-zero rc, rc 0 after a usage-limit notice at the end of
``runner.log``, or the agent waits on approval), ``dead`` (no
process and no rc; prints the resume command) or ``unknown`` (Herdr cannot be asked). An idle agent
is still ``running``: only its result and PR say it finished. A lane started with ``--result FILE``
probes ``done`` once that file exists and is not empty, even while its process or agent is still
alive, so a lane whose driver never exits does not hold the loop.

``worktree <lane> --branch B [--from REF]`` creates a lane worktree and prints its path: under
``[supervisor] lane_root``, or ``~/lanes/<slug>/<lane>`` on local disk when the checkout is on a
network file system, else beside the checkout as ``<repo>-<lane>``.

``cleanup`` releases finished lanes; a dry run unless ``--go``. Lane worktrees are registered
worktrees at a sibling path (``<repo>-...``), under the lane root, or at a record's cwd. One is removed with plain
``git worktree remove`` once the newest PR on its branch is merged or closed and none is open,
or, for a ``recorded`` lane, once its branch has no PR or its tree is detached and its HEAD is on a
remote branch. Untracked launchers (``run.sh``, ``*_runner.sh``), caches and main-checkout copies
(``.env``, ``HANDOFF.md``, ``.claude/settings.local.json``) never make a tree ``dirty``, and a
``recorded`` lane is no longer held by a HANDOFF ``carried`` line. A tree holding a non-empty
ignored file that is not disposable (raw data, a run database, an output dir) is held as
``raw-store``, since ``git worktree remove`` would delete it.
A lane tab is closed with ``herdr tab close`` only when every pane in it is settled, its worktree
is gone or removed in this run and its lane is not carried. A pane that reports a parent dir (not
a lane path) is attributed to the tab's recorded lane worktree when the record names one and no
pane reports a lane path. Anything uncertain is held and reported, never forced: ``carried``
(HANDOFF.md names it), ``detached``, ``detached-unpushed``, ``no-pr``, ``open-pr``, ``dirty``,
``unpushed``, ``raw-store``, ``keep`` (the tree holds a ``.reconcile-keep`` file), ``busy`` (a process has its cwd inside; ``busy-unknown`` without
/proc), ``lane <x> <state>`` (its record is not done or recorded), ``active`` and ``foreign`` (a
pane outside the lane paths and no recorded lane worktree to attribute the tab to). Planner, loop,
supervisor, manager and review-server tabs are never closed.

An agent lane names its model: ``--role`` picks it from the table in .agent/config.toml, ``--model``
picks another one the role lists (scripts/loop_models.py). A launcher script should start its agent
with scripts/loop_models.py run; the audit after each round reports one that did not.

    start LANE --cwd DIR (--cmd SCRIPT | --agent KIND [--role R] [--model M]) [--branch B]
               [--result FILE] | status [--json]
    recorded LANE [--note TEXT] | cleanup [--go]
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# A worktree holding this file is never removed by cleanup, even when a lane record names it as its
# cwd: shared trees (a suite runner, a checker) that lanes only run in.
KEEP_MARKER = ".reconcile-keep"
ROOT = Path(os.environ.get("ROUND_SUPERVISOR_ROOT", Path(__file__).resolve().parents[1]))
SELF = Path(__file__).resolve()
LANE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
PROTECTED = re.compile(r"round[-_ ]?loop|review[-_ ]?server|planner|supervisor|manager", re.I)
SETTLED = {"idle", "done", "unknown", None}  # any other pane state keeps the tab
RELEASABLE = {"done", "recorded"}  # a record in any other state keeps its tab and worktree
# A limit notice, not a mention of limits: the round prompt says "usage limit" and the dashboard
# says "time limit reached". Claude Code and agy (Antigravity) wordings are both covered. The
# supervisor reads its planner's screen with this too.
LIMIT_RE = re.compile(
    r"(?<!time )\blimit reached\b|\bquota (?:limit )?reached\b"
    r"|you['’]ve (?:hit|reached) your [^\n]{0,60}?\blimit\b"
    r"|out of (?:extra )?usage|rate.limited",
    re.I,
)
LOG_TAIL = 4096  # bytes of runner.log read for a limit notice after a zero exit
DELETED = " (deleted)"
Run = Callable[..., tuple[int, str]]


class LaneError(RuntimeError):
    """A precondition failed; nothing was started or changed."""


def _run(cmd: Sequence[str], timeout: float = 120) -> tuple[int, str]:
    try:
        done = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, done.stdout.strip() or done.stderr.strip()


def _pid_alive(pid: int, wrapper: str) -> bool:
    """Alive and running ``wrapper``, so a recycled pid reads as gone (``kill 0`` without /proc)."""
    if Path("/proc/self/cmdline").exists():
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return False
        return os.fsencode(wrapper) in argv
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _spawn(argv: list[str], cwd: Path, log: Path) -> None:
    """``setsid -f`` forks the detached child and returns at once."""
    with log.open("ab") as sink:
        try:
            subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, check=True)
        except FileNotFoundError as exc:
            raise LaneError(f"{exc.filename} not found; cannot detach the lane") from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise LaneError(f"detaching failed ({exc}); see {log}") from exc


def _cwds() -> list[str] | None:
    """Every other live process's cwd, or None when the process table cannot be read."""
    if not Path("/proc/self/cwd").exists():
        return None
    cwds = []
    for proc in Path("/proc").glob("[0-9]*"):
        if proc.name == str(os.getpid()):
            continue
        try:
            cwds.append(os.readlink(proc / "cwd"))
        except OSError:
            continue
    return cwds


@dataclass
class Seams:
    run: Run
    in_herdr: Callable[[], bool]
    pid_alive: Callable[[int, str], bool]
    spawn: Callable[[list[str], Path, Path], None]
    cwds: Callable[[], list[str] | None]


def default_seams() -> Seams:
    return Seams(
        run=_run,
        in_herdr=lambda: bool(os.environ.get("HERDR_ENV")) and shutil.which("herdr") is not None,
        pid_alive=_pid_alive,
        spawn=_spawn,
        cwds=_cwds,
    )


def _herdr(seams: Seams, *args: str) -> dict[str, Any] | None:
    """A subcommand's ``result``; ``{"_error": code}`` when Herdr reports one; None if unreachable."""
    rc, out = seams.run(["herdr", *args], 60)
    try:
        payload = json.loads(out or "{}")
    except json.JSONDecodeError:
        return None if rc else {}
    if not isinstance(payload, dict):
        return None
    if rc:
        error = payload.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        return {"_error": str(code)} if code else None
    result = payload.get("result")
    return result if isinstance(result, dict) else {}


def _ok(result: dict[str, Any] | None) -> bool:
    return result is not None and "_error" not in result


def _models() -> Any:
    """scripts/loop_models.py; a lane is never started without it."""
    path = SELF.with_name("loop_models.py")
    spec = importlib.util.spec_from_file_location("loop_models", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise LaneError(f"{path} is missing; lanes need it to name their model")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HERDR_NAME_MAX = 32  # Herdr refuses a longer agent name with invalid_agent_name
SLUG_MAX = HERDR_NAME_MAX - len("round-planner-")  # the longest name built on the slug
NETWORK_FS = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "9p", "fuse.sshfs", "ceph", "glusterfs", "fuse.glusterfs"}
)


def short_slug(raw: str) -> str:
    """A lowercase slug that fits every Herdr name built on it; a long one keeps a 4-hex hash tail.

    round_supervisor uses this one too, so the planner's and the lanes' names always agree.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "repo"
    if len(slug) <= SLUG_MAX:
        return slug
    return f"{slug[: SLUG_MAX - 5].rstrip('-')}-{hashlib.sha1(slug.encode()).hexdigest()[:4]}"


def _supervisor_config(root: Path) -> dict[str, Any]:
    try:
        section = tomllib.loads((root / ".agent" / "config.toml").read_text()).get("supervisor", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return section if isinstance(section, dict) else {}


def repo_slug(root: Path = ROOT) -> str:
    """The slug of ``[supervisor] name`` or the dir, shortened by :func:`short_slug`."""
    return short_slug(str(_supervisor_config(root).get("name") or root.name))


def lane_prefix(root: Path = ROOT) -> str:
    """The supervisor's naming rule: ``live-<slug>-``, slug from ``[supervisor] name`` or the dir."""
    return f"live-{repo_slug(root)}-"


def fs_type(path: Path, mountinfo: str = "/proc/self/mountinfo") -> str:
    """The file system type of the mount holding ``path`` (longest mount point), or ""."""
    best, kind = "", ""
    try:
        with open(mountinfo, encoding="utf-8") as fh:
            for line in fh:
                left, _, right = line.partition(" - ")
                fields = left.split()
                point = fields[4].replace("\\040", " ") if len(fields) > 4 else ""
                inside = str(path) == point or str(path).startswith(point.rstrip("/") + "/")
                if inside and len(point) > len(best):
                    best, kind = point, (right.split() or [""])[0]
    except OSError:
        return ""
    return kind


def lane_root(root: Path = ROOT, mountinfo: str = "/proc/self/mountinfo") -> Path | None:
    """Where lane worktrees go; None means beside the checkout (``<repo>-<lane>``).

    ``[supervisor] lane_root`` wins (``~`` expands, a relative path is taken from the checkout;
    "sibling" keeps the old place). Otherwise a checkout on a network file system gets
    ``~/lanes/<slug>``, when the home directory is on local disk: a checkout, build and
    ``git status`` there ran 4 to 17 times faster than on an NFS share of hard disks.
    """
    configured = _supervisor_config(root).get("lane_root")
    if configured == "sibling":
        return None
    if configured:
        return root / Path(str(configured)).expanduser()  # an absolute path replaces root
    home = Path.home()
    on_share = fs_type(root.resolve(), mountinfo) in NETWORK_FS
    if on_share and fs_type(home.resolve(), mountinfo) not in NETWORK_FS:
        return home / "lanes" / repo_slug(root)
    return None


def lane_dir_for(lane: str, root: Path = ROOT, base: Path | None = None) -> Path:
    """The worktree path of a lane: under the lane root, else beside the checkout."""
    return base / lane if base else root.with_name(f"{root.name}-{lane}")


def add_worktree(
    lane: str, branch: str, *, start: str = "", root: Path = ROOT, seams: Seams | None = None,
    base: Path | None = None,
) -> Path:  # fmt: skip
    """Create the lane's worktree on ``branch`` (new from ``start``, or existing) and return it."""
    seams = seams or default_seams()
    if not LANE_RE.fullmatch(lane):
        raise LaneError(f"lane name {lane!r}: use lowercase letters, digits and '-'")
    path = lane_dir_for(lane, root, base if base is not None else lane_root(root))
    if path.exists():
        raise LaneError(f"{path} already exists; pick another lane name or let cleanup release it")
    path.parent.mkdir(parents=True, exist_ok=True)
    rc, _ = seams.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], 60)
    if rc == 0 and not start:
        cmd = ["git", "-C", str(root), "worktree", "add", str(path), branch]
    else:
        cmd = ["git", "-C", str(root), "worktree", "add", "-b", branch, str(path), start or "HEAD"]
    rc, out = seams.run(cmd, 1800)
    if rc:
        raise LaneError(f"git worktree add failed: {out[:300]}")
    return path


def lanes_dir(root: Path) -> Path:
    return root / ".agent-runs" / "lanes"  # .agent-runs/ is already gitignored by bootstrap


def load_records(root: Path) -> list[dict[str, Any]]:
    records = []
    for path in sorted(lanes_dir(root).glob("*/lane.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record, dict) and record.get("lane"):
            records.append(record)
    return records


def _record_path(root: Path, lane: str) -> Path:
    return lanes_dir(root) / lane / "lane.json"


def _save(root: Path, record: dict[str, Any]) -> None:
    path = _record_path(root, record["lane"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _wrapper(script: Path, cwd: Path, out: Path, header: str) -> Path:
    pid, log, rc = (shlex.quote(str(out / n)) for n in ("runner.pid", "runner.log", "runner.rc"))
    body = f"""#!/usr/bin/env bash
# {header}
# Generated by scripts/lanes.py start; re-run that, never this file by hand.
# runner.pid: line 1 is this wrapper's pid (what `status` probes), line 2 the launcher's.
set -u
set -m  # the launcher gets its own process group, so a forwarded signal reaches all of it
cd {shlex.quote(str(cwd))} || exit 2
rm -f {rc}
child= pending=
# A signal can land after the fork but before child=$! runs: keep it, never drop it.
forward() {{ if [ -n "$child" ]; then kill -s "$1" "-$child" 2>/dev/null || kill -s "$1" "$child" 2>/dev/null; else pending=$1; fi; }}
trap 'forward TERM' TERM
trap 'forward INT' INT
trap 'forward HUP' HUP
bash {shlex.quote(str(script))} >> {log} 2>&1 &
child=$!; [ -z "$pending" ] || forward "$pending"
printf '%s\\nchild %s\\n' "$$" "$child" > {pid}
# Never `wait` while a trap can interrupt it: an interrupted wait can lose the launcher's status.
while kill -0 "$child" 2>/dev/null; do sleep 0.2; done
trap '' TERM INT HUP  # the launcher is gone: nothing left to forward
wait "$child"; status=$?
printf '%s\\n%s\\n' "$status" "$(date -u +%FT%TZ)" > {rc}
exit "$status"
"""
    path = out / "live_runner.sh"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def start(
    lane: str,
    *,
    cwd: Path,
    cmd: Path | None,
    agent: str | None,
    branch: str = "",
    root: Path = ROOT,
    prefix: str | None = None,
    seams: Seams | None = None,
    env: Mapping[str, str] | None = None,
    result: Path | None = None,
    role: str = "increment",
    model: str = "",
) -> dict[str, Any]:
    """Launch the lane outside the caller's session and return its saved record.

    ``result``: the file the lane writes when its work is finished (relative paths resolve
    against ``cwd``). Once it exists and is not empty the lane probes ``done`` even while its
    process or agent is still alive, so a lane that never exits does not hold the loop.
    """
    seams = seams or default_seams()
    env = os.environ if env is None else env
    if not LANE_RE.fullmatch(lane):
        raise LaneError(f"lane name {lane!r}: use lowercase letters, digits and '-'")
    if (agent is None) == (cmd is None):
        raise LaneError("give exactly one of --agent KIND or --cmd SCRIPT")
    label = (prefix or lane_prefix(root)) + lane
    out = lanes_dir(root) / lane
    if (previous := _record_path(root, lane)).is_file():
        state, detail = probe(json.loads(previous.read_text(encoding="utf-8")), seams)
        if state in ("running", "blocked", "unknown"):
            raise LaneError(f"lane {lane} is already {state} ({detail}); not relaunched")
    herdr = seams.in_herdr()
    if agent is not None and not herdr:
        raise LaneError("--agent needs Herdr (HERDR_ENV and herdr); use --cmd outside it")
    if herdr and not env.get("HERDR_WORKSPACE_ID"):
        raise LaneError("HERDR_WORKSPACE_ID is unset: start lanes from a pane in the loop's workspace")
    if cmd is not None and not cmd.is_file():
        raise LaneError(f"launcher script not found: {cmd}")
    if not cwd.is_dir():
        raise LaneError(f"lane worktree not found: {cwd}")
    agent_args: list[str] = []
    models = _models()
    try:
        table = models.load_table(root)
        if agent is not None:
            model = models.resolve(table, agent, role, model)
            mode = models.permission_mode(root)
            if agent == "agy" and role == "review":  # never skip permissions: the allow list instead
                perms = models.review_args(models.review_allow(root))
            else:
                perms = models.unattended_args(agent, mode)
            agent_args = [*perms, *models.launch_args(table, agent, model, role)]
    except models.ModelError as exc:
        raise LaneError(str(exc)) from exc
    if herdr:
        if agent is not None and _ok(_herdr(seams, "agent", "get", label)):
            raise LaneError(f"herdr agent {label} already exists; probe it, never duplicate it")
        tabs = _herdr(seams, "tab", "list") or {}
        if any(isinstance(t, dict) and t.get("label") == label for t in tabs.get("tabs", [])):
            raise LaneError(f"herdr tab {label} already exists; probe it, never duplicate it")
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("runner.pid", "runner.rc"):  # an earlier run's files must never be read
        (out / stale).unlink(missing_ok=True)
    result_file = (cwd / result).resolve() if result is not None else None
    if result_file is not None and result_file.exists():
        raise LaneError(f"result file {result_file} already exists; a new run must not read it")
    resume = [sys.executable, "scripts/lanes.py", "start", lane, "--cwd", str(cwd)]
    if agent is not None:
        resume += ["--agent", agent, "--role", role, "--model", model]
    else:
        resume += ["--cmd", str(cmd)]
    resume += ["--branch", branch] if branch else []
    resume += ["--result", str(result_file)] if result_file is not None else []
    record: dict[str, Any] = {
        "lane": lane, "label": label, "agent": "", "tab_id": "", "pane_id": "",
        "cwd": str(cwd.resolve()), "branch": branch, "kind": agent or "cmd",
        "model": model if agent is not None else "",
        "pid_file": str(out / "runner.pid"), "log": str(out / "runner.log"),
        "rc_file": str(out / "runner.rc"), "resume_cmd": shlex.join(resume),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "recorded": "",
        "result_file": str(result_file or ""),
    }  # fmt: skip
    wrapper = None
    if cmd is not None:
        wrapper = _wrapper(cmd.resolve(), cwd.resolve(), out, f"lane {lane}: {cmd}")
    if not herdr:
        assert wrapper is not None
        seams.spawn(["setsid", "-f", "nohup", "bash", str(wrapper)], cwd, out / "runner.log")
        _save(root, record)
        return record
    created = _herdr(
        seams, "tab", "create", "--workspace", env["HERDR_WORKSPACE_ID"],
        "--cwd", str(cwd), "--label", label, "--no-focus",
    )  # fmt: skip
    try:
        record["tab_id"] = str(created["tab"]["tab_id"])  # type: ignore[index]
        record["pane_id"] = str(created["root_pane"]["pane_id"])  # type: ignore[index]
    except (KeyError, TypeError) as exc:
        raise LaneError(f"herdr tab create returned no tab/pane: {created!r}") from exc
    _save(root, record)  # saved before launching, so a failed launch still leaves a probe-able tab
    if agent is not None:
        started = _herdr(
            seams, "agent", "start", label, "--kind", agent, "--pane", record["pane_id"],
            "--", *agent_args,
        )  # fmt: skip
        if not _ok(started):
            raise LaneError(f"herdr agent start {label} failed in pane {record['pane_id']}")
        record["agent"] = label
        _save(root, record)
    elif not _ok(_herdr(seams, "pane", "run", record["pane_id"], f"bash {shlex.quote(str(wrapper))}")):
        raise LaneError(f"herdr pane run failed in pane {record['pane_id']}")
    return record


def _first_int(path: Path) -> int | None:
    try:
        words = path.read_text(encoding="utf-8").split()
        return int(words[0]) if words else None
    except (OSError, ValueError):
        return None


def _limit_line(log: Path) -> str:
    """The usage-limit notice near the end of a lane log, if any: agy exits 0 on one."""
    try:
        with log.open("rb") as fh:
            fh.seek(max(0, fh.seek(0, os.SEEK_END) - LOG_TAIL))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    found = LIMIT_RE.search(tail)
    if not found:
        return ""
    start = tail.rfind("\n", 0, found.start()) + 1
    end = tail.find("\n", found.end())
    return tail[start : end if end >= 0 else None].strip()[:200]


def probe(record: Mapping[str, Any], seams: Seams) -> tuple[str, str]:
    """``(state, detail)``: running / done / recorded / blocked / dead / unknown."""
    if record.get("recorded"):
        return "recorded", str(record["recorded"])
    rc_file = Path(str(record.get("rc_file") or ""))
    if record.get("rc_file") and rc_file.is_file():
        rc = _first_int(rc_file)
        if rc != 0:
            return "blocked", f"rc {rc} ({rc_file})"
        if notice := _limit_line(Path(str(record.get("log") or rc_file.with_name("runner.log")))):
            return "blocked", f"rc 0, but runner.log ends on a usage limit: {notice}"
        return "done", f"rc 0 ({rc_file})"
    result_file = Path(str(record.get("result_file") or ""))
    if record.get("result_file") and result_file.is_file() and result_file.stat().st_size:
        return "done", f"result {result_file} written; its process may still be alive"
    pid_file = Path(str(record["pid_file"])) if record.get("pid_file") else None
    pid = _first_int(pid_file) if pid_file else None
    if pid is not None and pid_file and seams.pid_alive(pid, str(pid_file.parent / "live_runner.sh")):
        return "running", f"pid {pid}"
    if agent := str(record.get("agent") or ""):
        got = _herdr(seams, "agent", "get", agent) if seams.in_herdr() else None
        if got is None or got.get("_error") not in (None, "agent_not_found"):
            return "unknown", f"agent {agent}: Herdr cannot be asked; check from a Herdr pane"
        if "_error" not in got:
            status = (got.get("agent") or {}).get("agent_status") or "unknown"
            if status == "blocked":
                return "blocked", f"agent {agent} blocked (approval or question)"
            return "running", f"agent {agent} {status}; an idle agent is not a finished lane"
    gone = f"pid {pid} gone" if pid is not None else "no pid"
    return "dead", f"{gone}, no rc; resume: {record.get('resume_cmd', '')}"


def status_rows(root: Path = ROOT, seams: Seams | None = None) -> list[dict[str, Any]]:
    seams = seams or default_seams()
    rows = []
    for record in load_records(root):
        state, detail = probe(record, seams)
        rows.append({**record, "state": state, "detail": detail})
    return rows


def mark_recorded(root: Path, lane: str, note: str) -> dict[str, Any]:
    path = _record_path(root, lane)
    if not LANE_RE.fullmatch(lane) or not path.is_file():
        raise LaneError(f"no lane record for {lane!r} under {lanes_dir(root)}")
    record = json.loads(path.read_text(encoding="utf-8"))
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    record["recorded"] = f"{stamp} {note}".strip()
    _save(root, record)
    return record


def carried_lines(handoff: str) -> list[str]:
    """HANDOFF.md lines that carry a lane: under a heading about carried lanes, or saying so."""
    lines, in_section = [], False
    for line in handoff.splitlines():
        if line.startswith("#"):
            in_section = bool(re.search(r"carr", line, re.I))
            continue
        if re.search(r"\bno carried\b", line, re.I):
            continue
        if in_section or re.search(r"carr(y|ies|ied)", line, re.I):
            lines.append(line)
    return lines


def _is_carried(names: Iterable[str], carried: list[str]) -> bool:
    return any(
        re.search(rf"(?<![\w/-]){re.escape(n)}(?![\w-])", line)
        for n in names
        if n
        for line in carried
    )


def _worktrees(seams: Seams) -> dict[str, str]:
    rc, out = seams.run(["git", "worktree", "list", "--porcelain"], 60)
    if rc:
        raise LaneError(f"git worktree list failed: {out[:200]}")
    trees: dict[str, str] = {}
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
            trees[path] = ""
        elif line.startswith("branch ") and path:
            trees[path] = line.removeprefix("branch refs/heads/")
    return trees


# Untracked files that never make a lane tree dirty: launchers, caches and main-checkout copies.
DISPOSABLE_NAMES = frozenset(
    {".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".tox",
     ".nox"}
)  # fmt: skip
DISPOSABLE_PATHS = frozenset({".env", "HANDOFF.md", ".claude/settings.local.json"})
LAUNCHER_RE = re.compile(r"run\d*\.sh|[\w.-]*_runner\.sh")  # run.sh, run2.sh, live_runner.sh


def disposable(rel: str) -> bool:
    """A lane's own launcher, a cache dir or a main-checkout copy, matched by relative path."""
    path = Path(rel.strip('"').rstrip("/"))
    if not path.parts:
        return False
    if path.as_posix() in DISPOSABLE_PATHS or any(p in DISPOSABLE_NAMES for p in path.parts):
        return True
    return len(path.parts) == 1 and bool(LAUNCHER_RE.fullmatch(path.name))


def build_output(tree: Path, rel: str) -> bool:
    """Cargo's build dir: ``target/`` beside a Cargo.toml. It is rebuilt from source, never data."""
    path = Path(rel.strip('"').rstrip("/"))
    return (
        path.name == "target"
        and (tree / path).is_dir()
        and (tree / path.parent / "Cargo.toml").is_file()
    )


def _dirty(path: str, seams: Seams) -> bool:
    """Uncommitted work: any tracked change, or an untracked file that is not disposable."""
    rc, out = seams.run(["git", "-C", path, "status", "--porcelain"], 60)
    if rc:
        return True
    return any(not (ln.startswith("?? ") and disposable(ln[3:])) for ln in out.splitlines() if ln)


def _holds_raw(path: str, seams: Seams) -> str | None:
    """The first ignored path in the tree that holds data, or None (RS-01, LR-01).

    ``git status`` never reports ignored files and ``git worktree remove`` deletes them, so a
    tree holding any non-empty ignored path that is not :func:`disposable` (raw bodies under
    ``data/``, a run database, an output dir) is kept for an operator to move it out. The same
    rule applies inside an ignored directory: it holds the tree only through a non-empty,
    non-symlink, non-disposable file; empty files and empty directories never hold it (LR-06).
    """
    cmd = ["git", "-C", path, "ls-files", "--others", "--ignored", "--exclude-standard"]
    rc, out = seams.run([*cmd, "--directory"], 60)
    if rc:
        return "(ignored files unknown)"
    tree = Path(path)
    for rel in sorted(ln.strip().strip('"') for ln in out.splitlines() if ln.strip()):
        if disposable(rel) or build_output(tree, rel):
            continue
        target = tree / rel.rstrip("/")
        if target.is_file() and not target.is_symlink():
            if target.stat().st_size:
                return rel
        elif target.is_dir() and not target.is_symlink():
            for p in target.rglob("*"):
                if p.is_symlink() or not p.is_file() or not p.stat().st_size:
                    continue
                if not disposable(p.relative_to(tree).as_posix()):
                    return rel
    return None


def _size(target: Path) -> str:
    """Human-readable size of a held file or directory (symlinks not followed)."""
    try:
        if target.is_file():
            total = target.stat().st_size
        else:
            total = sum(
                p.stat().st_size for p in target.rglob("*") if p.is_file() and not p.is_symlink()
            )
    except OSError:
        return "size unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if total < 1024 or unit == "GB":
            return f"{total:.0f} {unit}" if unit == "B" else f"{total:.1f} {unit}"
        total /= 1024
    return "size unknown"


def _clear_disposable(path: str, seams: Seams) -> tuple[int, str]:
    """Delete untracked disposable files, which make plain ``git worktree remove`` refuse."""
    rc, out = seams.run(["git", "-C", path, "status", "--porcelain"], 60)
    if rc:
        return rc, out
    junk = [ln[3:].strip('"') for ln in out.splitlines() if ln.startswith("?? ")]
    junk = [rel for rel in junk if disposable(rel)]
    if not junk:
        return 0, ""
    return seams.run(["git", "-C", path, "clean", "-fdx", "--", *junk], 60)


def _unpushed(path: str, seams: Seams) -> bool:
    """HEAD has commits on no remote branch (origin/main included)."""
    rc, out = seams.run(["git", "-C", path, "rev-list", "HEAD", "--not", "--remotes"], 60)
    return bool(rc or out)


def _tree_hold(path: str, branch: str, seams: Seams, recorded: bool = False) -> str | None:
    """Why this lane worktree must stay (busy aside), or None when its work is finished.

    ``recorded``: the lane's record is written up, so a detached tree or a branch with no PR is
    released once nothing in it is uncommitted or unpushed.
    """
    if not branch:
        if not recorded:
            return "detached"
        if _dirty(path, seams):
            return "dirty"
        return "detached-unpushed" if _unpushed(path, seams) else None
    rc, out = seams.run(
        ["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "state"], 60
    )
    if rc:
        return "unreachable"
    try:
        states = [pr["state"] for pr in json.loads(out or "[]")]
    except (json.JSONDecodeError, KeyError, TypeError):
        return "unreachable"
    if not states and not recorded:
        return "no-pr"
    if "OPEN" in states:
        return "open-pr"
    if _dirty(path, seams):
        return "dirty"
    return "unpushed" if _unpushed(path, seams) else None


def _inside(path: str, cwds: Iterable[str]) -> bool:
    return any(c == path or c.startswith(path + "/") for c in cwds)


def _ran_outside_trees(
    record: Mapping[str, Any] | None, raw: Sequence[str], trees: Iterable[str]
) -> bool:
    """A finished lane that ran outside every worktree (a gate or data dir): its tab keeps nothing.

    Every pane must sit in the record's own cwd, so a pane elsewhere still reads as foreign.
    """
    if not record or record["state"] not in RELEASABLE or not raw:
        return False
    home = str(record.get("cwd") or "")
    panes = [c.removesuffix(DELETED) for c in raw]
    if not home or any(_inside(t, [home, *panes]) for t in trees):  # a pane in a worktree keeps it
        return False
    return all(c and _inside(home, [c]) for c in panes)


BUILD_IDLE_S = 3 * 3600  # a build dir untouched this long, and used by no process, is left over
BUILD_MARKERS = tuple(
    f"{sub}{name}"
    for sub in ("", "*/")
    for name in ("CACHEDIR.TAG", "debug/.cargo-lock", "release/.cargo-lock", "debug/.fingerprint")
)


def _is_build_dir(path: Path) -> bool:
    """A cargo target directory (or a folder holding one): regenerated by the next build."""
    return not (path / ".git").exists() and any(next(path.glob(m), None) for m in BUILD_MARKERS)


def _newest(path: Path, limit: int = 4000) -> float:
    """Latest mtime among the first ``limit`` directories' entries: enough to see a live build."""
    newest = path.stat().st_mtime
    for count, (folder, _dirs, files) in enumerate(os.walk(path)):
        for name in files[:50]:
            with contextlib.suppress(OSError):
                newest = max(newest, os.lstat(os.path.join(folder, name)).st_mtime)
        if count > limit:
            break
    return newest


def _proc_refs(proc: Path = Path("/proc")) -> list[str] | None:
    """Every live process's cwd, CARGO_TARGET_DIR and command line; None when /proc is unreadable."""
    if not proc.is_dir():
        return None
    refs: list[str] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            refs.append(os.readlink(entry / "cwd"))
            refs.append((entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace"))
            for item in (entry / "environ").read_bytes().split(b"\0"):
                if item.startswith(b"CARGO_TARGET_DIR="):
                    refs.append(item.split(b"=", 1)[1].decode(errors="replace"))
    return refs


def build_places(root: Path = ROOT) -> list[Path]:
    """Where lanes and gates leave build output outside their worktrees: the lane root (and its
    ``targets/``) and this user's entries in the temp directory."""
    places: list[Path] = []
    local = lane_root(root)
    if local and local.is_dir():
        places += [p for p in sorted(local.iterdir()) if p.name != "targets"]
        places += sorted((local / "targets").glob("*"))
    tmp = Path(tempfile.gettempdir())
    with contextlib.suppress(OSError):
        places += [p for p in sorted(tmp.iterdir()) if p.lstat().st_uid == os.getuid()]
    return places


def sweep_builds(
    places: Iterable[Path], *, go: bool, refs: list[str] | None, now: float | None = None
) -> list[str]:
    """Remove build output nothing cleans up: a cargo target dir outside every worktree, idle for
    BUILD_IDLE_S and named by no live process (cwd, CARGO_TARGET_DIR, command line). Lane
    cleanup only removes worktrees, so a per-lane or per-gate CARGO_TARGET_DIR elsewhere (6-7 GB
    each) otherwise stays for good and fills the disk."""
    if refs is None:
        return ["build dirs skipped: no process list"]
    now = now or time.time()
    report: list[str] = []
    for path in places:
        try:
            if path.is_symlink() or not path.is_dir() or not _is_build_dir(path):
                continue
            if any(str(path) in ref for ref in refs) or now - _newest(path) < BUILD_IDLE_S:
                continue
        except OSError:
            continue
        size = _size(path)
        if not go:
            report.append(f"would remove build dir {path} ({size})")
            continue
        shutil.rmtree(path, ignore_errors=True)
        gone = not path.exists()
        report.append(f"removed build dir {path} ({size})" if gone else f"hold build dir {path}: remove failed")
    return report


def cleanup(
    *,
    root: Path = ROOT,
    prefix: str | None = None,
    go: bool = False,
    handoff: str | None = None,
    seams: Seams | None = None,
    settle: float = 2.0,
    builds: bool = False,
) -> list[str]:
    """Tabs first, so a finished lane's idle shell no longer pins its worktree; then worktrees;
    then, with ``builds``, build output left outside the worktrees (:func:`sweep_builds`)."""
    seams = seams or default_seams()
    prefix = prefix or lane_prefix(root)
    if handoff is None:
        path = root / "HANDOFF.md"
        handoff = path.read_text(encoding="utf-8") if path.is_file() else ""
    carried = carried_lines(handoff)
    rows = status_rows(root, seams)
    by_cwd = {r["cwd"]: r for r in rows if r.get("cwd")}
    by_label = {r["label"]: r for r in rows if r.get("label")}

    local = lane_root(root)

    def lane_path(path: str) -> bool:
        if path == str(root):
            return False
        return path.startswith(f"{root}-") or path in by_cwd or bool(local and _inside(str(local), [path]))

    def record_hold(record: Mapping[str, Any] | None) -> str | None:
        if record is None or record["state"] in RELEASABLE:
            return None
        return f"lane {record['lane']} {record['state']}"

    report: list[str] = []
    trees = _worktrees(seams)
    holds: dict[str, str | None] = {}
    for path, branch in sorted(trees.items()):
        if not lane_path(path):
            continue
        if (Path(path) / KEEP_MARKER).exists():  # a shared tree a lane only ran in, never its own
            holds[path] = f"keep ({KEEP_MARKER})"
            continue
        record = by_cwd.get(path)
        names = [path, Path(path).name, *((record["label"], record["lane"]) if record else ())]
        recorded = bool(record) and record["state"] == "recorded"  # type: ignore[index]
        if not recorded and _is_carried(names, carried):
            holds[path] = "carried"
        else:
            holds[path] = record_hold(record) or _tree_hold(path, branch, seams, recorded)
        if not holds[path] and (held := _holds_raw(path, seams)):
            size = _size(Path(path) / held.rstrip("/"))
            holds[path] = f"raw-store {held} ({size}; move it out of the tree, then rerun cleanup)"

    tabs_result = _herdr(seams, "tab", "list")
    panes_result = _herdr(seams, "pane", "list") if _ok(tabs_result) else None
    if not _ok(tabs_result) or not _ok(panes_result):
        report.append("tabs skipped: herdr tab or pane list failed")
    tabs = (tabs_result or {}).get("tabs", []) if _ok(panes_result) else []
    panes = (panes_result or {}).get("panes", []) if _ok(panes_result) else []
    freed: set[str] = set()
    for meta in tabs:
        label, tab_id = str(meta.get("label", "")), str(meta.get("tab_id", ""))
        if not label.startswith(prefix) or PROTECTED.search(label):
            continue
        mine = [p for p in panes if p.get("tab_id") == tab_id]
        raw = [str(p.get("cwd") or "") for p in mine]
        paths = {c.removesuffix(DELETED) for c in raw}
        statuses = {p.get("agent_status") for p in mine}
        record = by_label.get(label)
        hold: str | None = None
        if statuses - SETTLED:
            hold = "active: " + ",".join(sorted(str(s) for s in statuses - SETTLED))
        elif (not record or record["state"] != "recorded") and _is_carried(
            [label, *paths, *((record["lane"],) if record else ())], carried
        ):
            hold = "carried"
        elif hold := record_hold(record):
            pass
        elif not paths or not all(
            lane_path(c.removesuffix(DELETED)) and (c.endswith(DELETED) or c in trees) for c in raw
        ):
            home = str(record.get("cwd") or "") if record else ""
            if (
                record
                and lane_path(home)
                and raw
                and all(c and not lane_path(c.removesuffix(DELETED)) for c in raw)
            ):
                paths = {home}  # a pane reports a parent dir; the record names the lane worktree
                if any(p in trees and holds.get(p) for p in paths):
                    hold = "worktree-kept"
            elif _ran_outside_trees(record, raw, trees):
                paths = set()  # nothing to remove after it: the tab is all that is left
            else:
                hold = "foreign"  # a pane outside the lane paths, with no record to attribute it to
        elif any(p in trees and holds.get(p) for p in paths):
            hold = "worktree-kept"
        else:
            hold = None
        if hold == "carried":  # a lane carried by its tab name keeps its worktree too
            holds.update({p: "carried" for p in paths if p in holds})
        if hold:
            report.append(f"hold tab {tab_id} {label}: {hold}")
        elif not go:
            report.append(f"would close tab {tab_id} {label}")
            freed |= paths
        elif _ok(_herdr(seams, "tab", "close", tab_id)):
            report.append(f"closed tab {tab_id} {label}")
            freed |= paths
        else:
            report.append(f"hold tab {tab_id} {label}: close failed")

    if go and freed and settle:
        time.sleep(settle)  # let the closed tabs' shells exit
    cwds = seams.cwds()  # re-read: closing a tab ends its shell
    if cwds is not None and not go:  # a dry run cannot close tabs, so it assumes their shells go
        cwds = [c for c in cwds if not any(_inside(f, [c]) for f in freed)]
    removed = False
    for path, hold in holds.items():
        branch = trees[path] or "detached"
        if not hold:
            hold = "busy-unknown" if cwds is None else ("busy" if _inside(path, cwds) else None)
        if hold:
            report.append(f"hold {path} ({branch}): {hold}")
        elif not go:
            report.append(f"would remove {path} ({branch})")
        else:
            rc, out = _clear_disposable(path, seams)
            if not rc:
                rc, out = seams.run(["git", "worktree", "remove", path], 120)
            if rc:
                report.append(f"hold {path} ({branch}): remove failed: {out[:160]}")
            else:
                report.append(f"removed {path} ({branch})")
                removed = True
    if removed:
        seams.run(["git", "worktree", "prune"], 60)
    if builds:
        report += sweep_builds(build_places(root), go=go, refs=_proc_refs())
    return report or ["no lanes to release"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    start_p = sub.add_parser("start", help="start a lane that outlives this session")
    start_p.add_argument("lane")
    start_p.add_argument("--cwd", type=Path, required=True, help="the lane worktree")
    how = start_p.add_mutually_exclusive_group(required=True)
    how.add_argument("--cmd", type=Path, help="launcher script, run under the pid/log/rc wrapper")
    how.add_argument("--agent", help="Herdr agent kind, e.g. claude or codex")
    start_p.add_argument("--role", choices=("increment", "review", "watch"), default="increment")
    start_p.add_argument("--model", default="", help="--agent: another model the role lists")
    start_p.add_argument("--branch", default="", help="the lane's branch, for the record")
    start_p.add_argument(
        "--result", type=Path, help="file the lane writes when finished; marks it done even if alive"
    )
    status_p = sub.add_parser("status", help="probe every recorded lane")
    status_p.add_argument("--json", action="store_true")
    rec_p = sub.add_parser("recorded", help="mark a finished lane as written up")
    rec_p.add_argument("lane")
    rec_p.add_argument("--note", default="")
    clean_p = sub.add_parser("cleanup", help="release finished lanes; a dry run unless --go")
    clean_p.add_argument("--go", action="store_true")
    wt_p = sub.add_parser("worktree", help="create a lane worktree (local disk when the repo is on NFS)")
    wt_p.add_argument("lane")
    wt_p.add_argument("--branch", required=True, help="the lane's branch; new unless it exists")
    wt_p.add_argument("--from", dest="start", default="", help="start point of a new branch (HEAD)")
    args = parser.parse_args(argv)
    try:
        if args.action == "start":
            record = start(
                args.lane, cwd=args.cwd, cmd=args.cmd, agent=args.agent, branch=args.branch,
                result=args.result, role=args.role, model=args.model,
            )  # fmt: skip
            print(f"started {record['label']} in {record['cwd']}")
            if record["agent"]:
                print(f'next: herdr agent prompt {record["agent"]} "<the lane\'s full task>"')
        elif args.action == "status":
            rows = status_rows()
            if args.json:
                print(json.dumps(rows, indent=2))
            for row in [] if args.json else rows:
                print(f"{row['label']}  {row['state']}  {row['detail']}")
            if not rows and not args.json:
                print(f"no lanes recorded under {lanes_dir(ROOT)}")
        elif args.action == "recorded":
            print(f"recorded {mark_recorded(ROOT, args.lane, args.note)['label']}")
        elif args.action == "worktree":
            print(add_worktree(args.lane, args.branch, start=args.start))
        else:
            for line in cleanup(go=args.go, builds=True):
                print(line)
    except LaneError as exc:
        print(f"lanes.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

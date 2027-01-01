"""Small local round ledger. Run writes serially from one coordinator checkout."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def git(repo, *args):
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
        ).strip()
    except subprocess.CalledProcessError as error:
        raise ValueError(error.stderr.strip() or f"git {args[0]} failed") from None


def commit(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def identifier(value):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value), "Unsafe identifier")
    return value


def inside(root, relative):
    require(
        text(relative) and not Path(relative).is_absolute(), "Expected a relative path"
    )
    path = (root / relative).resolve()
    require(path.is_relative_to(root.resolve()), "Path escapes its record directory")
    return path


def read(path):
    return json.loads(path.read_text())


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def goal_section(config):
    """The optional [goal] section: the repo's owner id plus a status file or a status command.

    None without one; then the goal rules (assign --row/--repair, the fix cap) do not apply.
    """
    goal = config.get("goal")
    if goal is None:
        return None
    require(isinstance(goal, dict) and text(goal.get("repo")), "[goal] needs repo = <owner id>")
    command = goal.get("command")
    require(
        text(goal.get("status"))
        or (isinstance(command, list) and command and all(text(arg) for arg in command)),
        '[goal] needs status = "<path>" or command = [argv printing the status JSON]',
    )
    return goal


def goal_config(repo):
    try:
        return goal_section(tomllib.loads((repo / ".agent" / "config.toml").read_text()))
    except FileNotFoundError:
        return None
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f".agent/config.toml: {error}") from None


def goal_rows(goal, repo):
    """Row id -> row ({state, owner, detail, ...}) from the goal's status JSON.

    The JSON is {"rows": {id: row}}, {"rows": [row with id]} or that list alone.
    """
    if goal.get("command"):
        done = subprocess.run(
            goal["command"], cwd=repo, capture_output=True, text=True, timeout=120, check=False
        )
        require(done.returncode == 0, f"goal command failed: {done.stderr.strip()[:200]}")
        data = json.loads(done.stdout)
    else:
        data = read(repo / Path(goal["status"]).expanduser())
    rows = data.get("rows") if isinstance(data, dict) else data
    if isinstance(rows, list):
        rows = {row.get("id"): row for row in rows if isinstance(row, dict)}
    require(isinstance(rows, dict), "Goal status needs rows")
    return {key: row for key, row in rows.items() if isinstance(row, dict)}


def repairs(manifest, name):
    """Repair results for an assignment: its results after the first, plus its repairs' results."""
    own = max(0, len(manifest["assignments"][name]["results"]) - 1)
    return own + sum(
        len(a["results"]) for a in manifest["assignments"].values() if a.get("repair") == name
    )


def bound_packet(root, assignment):
    packet = inside(root, assignment["packet"])
    require(
        hashlib.sha256(packet.read_bytes()).hexdigest() == assignment["packet_sha256"],
        "Packet changed after assignment",
    )


def later_base(repo, round_base, base):
    """An assignment made after the round opened may pin a later commit that contains its base."""
    if not isinstance(base, str) or not FULL_SHA.fullmatch(base):
        return False
    try:
        git(repo, "merge-base", "--is-ancestor", round_base, base)
    except ValueError:
        return False
    return True


def validate_result(repo, data, manifest, assignment):
    require(
        data["base_sha"] == manifest["base_sha"]
        or later_base(repo, manifest["base_sha"], data["base_sha"]),
        "Result base mismatch",
    )
    require(
        data["packet_sha256"] == assignment["packet_sha256"], "Result packet mismatch"
    )
    status = data.get("status", "result-ready")
    require(status in {"result-ready", "blocked"}, "Unknown result status")
    if status == "blocked":
        require(text(data.get("reason")), "Blocked result needs a reason")
        return status
    require(
        isinstance(data["head_sha"], str) and FULL_SHA.fullmatch(data["head_sha"]),
        "Result needs a full head SHA",
    )
    require(text(data["pr"]), "Result needs a PR reference")
    require(
        isinstance(data["checks"], list) and data["checks"],
        "Result needs check evidence",
    )
    for check in data["checks"]:
        require(
            isinstance(check["command"], list)
            and check["command"]
            and all(text(arg) for arg in check["command"]),
            "Check needs command argv",
        )
        require(
            check["status"] in {"passed", "failed", "skipped", "unavailable"},
            "Unknown check status",
        )
        require(text(check["evidence"]), "Check needs an evidence reference or summary")
    return status


def initialize(repo, root, args):
    require(not root.exists(), "Round already exists")
    require(not git(repo, "status", "--porcelain"), "Start from a clean checkout")
    try:
        git(repo, "check-ignore", "-q", ".agent-runs/probe")
    except ValueError:
        raise ValueError(
            "Add .agent-runs/ to .gitignore before initializing a round"
        ) from None
    base = commit(repo, args.base)
    for other in root.parent.glob("*/round.json"):
        try:
            state = read(other).get("state")
        except ValueError:
            raise ValueError(f"Unreadable round record: {other}") from None
        require(state == "closed", f"Unreconciled round: {other.parent.name}")
    save(
        root / "round.json",
        {
            "version": 1,
            "id": args.round,
            "base_sha": base,
            "state": "open",
            "assignments": {},
        },
    )


def assign(repo, root, manifest, args):
    identifier(args.assignment)
    assignments = manifest["assignments"]
    require(args.assignment not in assignments, "Assignment already exists")
    require(text(args.item), "Item must not be empty")
    git(repo, "check-ref-format", "--branch", args.branch)
    require(
        all(
            (a["item"] != args.item or a["state"] == "cancelled")
            and a["branch"] != args.branch
            for a in assignments.values()
        ),
        "Item or branch already assigned",
    )
    goal = goal_config(repo)
    if args.row:
        require(goal, "--row needs a [goal] section in .agent/config.toml")
        row = goal_rows(goal, repo).get(args.row)
        require(row, f"Goal row {args.row} is not in the goal status")
        require(
            row.get("owner") == goal["repo"],
            f"Goal row {args.row} is owned by {row.get('owner')}, not {goal['repo']}",
        )
        require(row.get("state") == "red", f"Goal row {args.row} is {row.get('state')}, not red")
    if args.repair:
        target = assignments.get(args.repair)
        require(
            target and target["state"] not in {"merged", "cancelled"},
            f"--repair {args.repair} names no in-flight assignment of this round",
        )
    require(
        not goal or bool(args.row) != bool(args.repair),
        "This repo has a [goal]: assign --row <a red row it owns> or --repair <an in-flight "
        "assignment>; with neither, end the round in a goal wait (complete --outcome wait "
        "--cause goal-blocked)",
    )
    spec = Path(args.spec).read_text()
    require(spec.strip(), "Assignment spec is empty")
    relative = f"prompts/{args.assignment}.md"
    packet = inside(root, relative)
    require(
        not packet.exists(), "Packet already exists; inspect interrupted assignment"
    )
    packet.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"# Assignment {manifest['id']}/{args.assignment}\n\n"
        f"Base-SHA: {manifest['base_sha']}\nItem: {args.item}\nBranch: {args.branch}\n\n"
        "Use an isolated checkout of this base. Return revision-bound evidence; do not merge.\n\n"
        + spec
    )
    packet.write_text(content)
    assignments[args.assignment] = {
        "item": args.item,
        "branch": args.branch,
        "packet": relative,
        "packet_sha256": hashlib.sha256(packet.read_bytes()).hexdigest(),
        "state": "assigned",
        "results": [],
    }
    if args.row or args.repair:
        # A repair of a repair is recorded against the original assignment, so the fix cap
        # counts every repair result of one piece of work together.
        root_name = args.repair and (assignments[args.repair].get("repair") or args.repair)
        row = args.row or assignments[args.repair].get("row")
        assignments[args.assignment].update(
            {k: v for k, v in (("row", row), ("repair", root_name)) if v}
        )


def record(repo, root, manifest, args):
    data = read(Path(args.result))
    assignment = manifest["assignments"][data["assignment"]]
    require(
        assignment["state"] not in {"merged", "cancelled"}, "Assignment is terminal"
    )
    bound_packet(root, assignment)
    status = validate_result(repo, data, manifest, assignment)
    repaired = assignment.get("repair") or data["assignment"]
    # Fix cap ([goal] repos): a result after the first, or any repair's, is a repair result.
    is_repair = bool(assignment["results"] or assignment.get("repair"))
    if is_repair and repairs(manifest, repaired) >= 2 and goal_config(repo):
        require(
            text(args.ruling),
            f"{repaired} has had two repair results: merge it with the residual findings "
            "filed as one follow-up if the gate is green, else park it; a third repair "
            "needs --ruling",
        )
        assignment.setdefault("repair_rulings", []).append(args.ruling)
    path = f"results/{data['assignment']}-{len(assignment['results']) + 1}.json"
    target = inside(root, path)
    require(
        not target.exists(), "Result already exists; inspect interrupted submission"
    )
    save(target, data)
    assignment["results"].append(path)
    assignment["state"] = status


def waived_checks(checks, args):
    """Split the unpassed checks a merge may carry into (skipped, failed) records; refuse others.

    An optional check may be skipped or unavailable, never failed. A failed check needs the
    operator's ruling and a follow-up item. Neither is ever recorded as passed.
    """
    optional = set(args.optional or [])
    accepted = set(args.accept_failed or [])
    require(
        not accepted or (text(args.ruling) and text(args.follow_up)),
        "--accept-failed needs --ruling and --follow-up",
    )
    skipped, failed = [], []
    for check in checks:
        command, status = check["command"], check["status"]
        declared = check.get("required", True) is False
        if status == "passed":
            continue
        if status == "failed" and command[0] in accepted:
            failed.append(
                {
                    "command": command,
                    "status": status,
                    "evidence": check["evidence"],
                    "accepted_by_ruling": args.ruling,
                    "follow_up": args.follow_up,
                }
            )
            continue
        require(
            status != "failed" and (declared or command[0] in optional),
            "Not all required checks passed",
        )
        skipped.append(
            {
                "command": command,
                "status": status,
                "reason": check["evidence"],
                "waived_by": "result required:false"
                if declared
                else f"resolve --optional {command[0]}",
            }
        )
    return skipped, failed


def resolve(repo, root, manifest, args):
    assignment = manifest["assignments"][args.assignment]
    require(
        assignment["state"] not in {"merged", "cancelled"}, "Assignment is terminal"
    )
    require(text(args.evidence), "Resolution needs review or cancellation evidence")
    if args.outcome == "merged":
        bound_packet(root, assignment)
        require(assignment["state"] == "result-ready", "No candidate result to resolve")
        result = read(inside(root, assignment["results"][-1]))
        validate_result(repo, result, manifest, assignment)
        require(text(args.head), "Merged resolution needs the reviewed --head")
        require(
            args.head == result["head_sha"],
            "Review does not match the current result head",
        )
        skipped, failed = waived_checks(result["checks"], args)
        require(
            args.merge and FULL_SHA.fullmatch(args.merge),
            "Supply the actual full merge SHA",
        )
        assignment["merge_sha"] = commit(repo, args.merge)
        assignment["reviewed_head"] = args.head
        if skipped:
            assignment["optional_skipped"] = skipped
        if failed:
            assignment["failed_accepted"] = failed
            assignment["partial"] = True
    assignment["state"] = args.outcome
    assignment["resolution"] = args.evidence


def validate_handoff(handoff):
    """Shape checks shared by close and check-handoff; Main-SHA identity is close's job."""
    require(
        len(handoff.splitlines()) <= 50 and len(handoff.split()) <= 500,
        "Handoff is too long",
    )
    timestamp = re.search(
        r"^Generated-UTC: ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)$",
        handoff,
        re.MULTILINE,
    )
    require(timestamp is not None, "Handoff needs Generated-UTC: YYYY-MM-DDTHH:MM:SSZ")
    try:
        datetime.strptime(timestamp[1], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("Handoff Generated-UTC must be a valid UTC timestamp") from None
    for heading in ("Round delta", "Open work", "Next action"):
        section = re.search(
            rf"^## {heading}[ \t]*\n(.*?)(?=^## |\Z)",
            handoff,
            re.MULTILINE | re.DOTALL,
        )
        body = re.sub(r"<!--.*?-->", "", section[1], flags=re.DOTALL) if section else ""
        # Template placeholders such as <One exact action> are not content; autolinks are.
        body = re.sub(
            r"^[ \t]*<(?![^>\n]*://)[^<>\n]*>[ \t]*$", "", body, flags=re.MULTILINE
        )
        require(re.search(r"\w", body), f"Handoff needs a nonempty '{heading}' section")
    require(
        re.search(r"^Main-SHA: (?:[0-9a-f]{40}|[0-9a-f]{64})$", handoff, re.MULTILINE),
        "Handoff needs Main-SHA: <full commit SHA>",
    )


def close(repo, root, manifest, args):
    require(
        all(
            a["state"] in {"merged", "cancelled"}
            for a in manifest["assignments"].values()
        ),
        "Unresolved assignments remain",
    )
    final = commit(repo, args.main)
    for assignment in manifest["assignments"].values():
        if assignment["state"] == "merged":
            git(repo, "merge-base", "--is-ancestor", assignment["merge_sha"], final)
    reference = args.reconciliation
    url = urlsplit(reference)
    if url.scheme:
        require(
            url.scheme in {"https", "http"} and url.hostname,
            "Reconciliation URL needs HTTP(S) and a host",
        )
    else:
        reference = inside(repo, reference).relative_to(repo).as_posix()
        evidence = git(repo, "show", f"{final}:{reference}")
        require(
            evidence.strip(),
            "Local reconciliation evidence must be committed at final main",
        )
    handoff = inside(repo, args.handoff).read_text()
    require(
        f"Main-SHA: {final}" in handoff.splitlines(),
        "Handoff must name the final main SHA",
    )
    validate_handoff(handoff)
    require(text(args.evidence), "Closure needs final verification evidence")
    manifest.update(
        state="closed",
        final_main_sha=final,
        reconciliation=reference,
        handoff=args.handoff,
        closure_evidence=args.evidence,
    )


def reconcile_result(root, args):
    """Store passing local-gate evidence for a records-only reconcile head; no base equality.

    scripts/merge_guard.py accepts it for a PR that changes only `[merge_guard] record_paths`.
    """
    require(FULL_SHA.fullmatch(args.head or ""), "--head must be a full commit SHA")
    data = read(Path(args.result))
    require(isinstance(data, dict), "Result must be a JSON object")
    require(data.get("head_sha", args.head) == args.head, "Result head does not match --head")
    checks = data.get("checks")
    require(isinstance(checks, list) and checks, "Result needs gate checks")
    require(all(isinstance(c, dict) for c in checks), "Each check must be an object")
    require(all(c.get("status") == "passed" for c in checks), "Not all gate checks passed")
    save(root / f"reconcile-{args.head[:12]}.json", dict(data, head_sha=args.head))


def parser():
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--repo", type=Path, default=Path.cwd())
    actions = command.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "check-handoff", help="Validate a handoff's shape without touching any round"
    ).add_argument("handoff", type=Path)
    reconcile = actions.add_parser(
        "reconcile-result", help="Store passing local-gate evidence for a reconcile PR head"
    )
    reconcile.add_argument("round")
    reconcile.add_argument("--head", required=True)
    reconcile.add_argument("--result", required=True)
    for name in ("init", "assign", "record", "resolve", "close", "status"):
        sub = actions.add_parser(name)
        sub.add_argument("round")
        if name == "init":
            sub.add_argument("--base", required=True)
        elif name == "assign":
            sub.add_argument("assignment")
            for field in ("item", "branch", "spec"):
                sub.add_argument(f"--{field}", required=True)
            sub.add_argument("--row", help="[goal] repos: the red goal row this repo owns")
            sub.add_argument("--repair", help="the in-flight assignment this one repairs")
        elif name == "record":
            sub.add_argument("--result", required=True)
            sub.add_argument("--ruling", help="[goal] repos: the ruling behind a third repair")
        elif name == "resolve":
            sub.add_argument("assignment")
            sub.add_argument(
                "--outcome", choices=["merged", "cancelled"], required=True
            )
            sub.add_argument("--head")
            sub.add_argument("--merge")
            sub.add_argument(
                "--optional",
                action="append",
                metavar="ARGV0",
                help="command name of a check the assignment made optional; it may be skipped",
            )
            sub.add_argument(
                "--accept-failed",
                action="append",
                metavar="ARGV0",
                help="command name of a failed check an operator ruling accepts; it stays failed",
            )
            sub.add_argument("--ruling", help="reference to the ruling behind --accept-failed")
            sub.add_argument("--follow-up", help="backlog item that follows up the failed check")
            sub.add_argument("--evidence", required=True)
        elif name == "close":
            sub.add_argument(
                "--reconciliation",
                required=True,
                help="Tracked file path or HTTP(S) reconciliation evidence URL",
            )
            for field in ("main", "handoff", "evidence"):
                sub.add_argument(f"--{field}", required=True)
    return command


def main():
    args = parser().parse_args()
    try:
        if args.action == "check-handoff":
            validate_handoff(args.handoff.read_text())
            print(f"{args.handoff}: valid handoff")
            return 0
        repo = args.repo.resolve()
        require(
            Path(git(repo, "rev-parse", "--show-toplevel")).resolve() == repo,
            "--repo must name the repository root",
        )
        root = inside(repo, f".agent-runs/{identifier(args.round)}")
        if args.action == "init":
            initialize(repo, root, args)
        else:
            manifest = read(root / "round.json")
            require(
                manifest["version"] == 1 and manifest["id"] == args.round,
                "Unsupported or mismatched round record",
            )
            if args.action == "status":
                print(json.dumps(manifest, indent=2))
                return 0
            if args.action == "reconcile-result":
                reconcile_result(root, args)
                print(f"{args.round}: {args.action} recorded")
                return 0
            require(manifest["state"] == "open", "Round is closed")
            if args.action == "assign":
                assign(repo, root, manifest, args)
            elif args.action == "record":
                record(repo, root, manifest, args)
            elif args.action == "resolve":
                resolve(repo, root, manifest, args)
            elif args.action == "close":
                close(repo, root, manifest, args)
            save(root / "round.json", manifest)
        print(f"{args.round}: {args.action} recorded")
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"Cannot {args.action}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

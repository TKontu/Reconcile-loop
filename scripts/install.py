#!/usr/bin/env python3
"""Install or update the Reconcile-loop pack in a project, preserving local edits.

One command, from the root of a clean checkout of your project (pin a release with --ref):

    curl -fsSL https://raw.githubusercontent.com/TKontu/Reconcile-loop/main/scripts/install.py \
        | python3 - . --all

From a clone of the pack: python3 path/to/Reconcile-loop/scripts/install.py path/to/project --all

Run it again to update. Unmodified files are replaced; a file you edited, or one the project had
before, is kept and the pack's version is written beside it as *.pack-new. Standard library only.

--shim (from a clean local clone): the supervisor and merge-guard scripts become small shims that run
that clone's copy against the project, so several projects share one version instead of drifting
apart. Keep the clone at a release (git checkout v0.3.0) and update it on purpose; every shimmed
project runs whatever it holds. Project behaviour belongs in .agent/config.toml, not in the scripts.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = "https://github.com/TKontu/Reconcile-loop"
LOCK = ".agent/pack.lock"
CORE = [
    "SPEC.md",
    ".agent/commands/*.md",
    ".agent/config.example.toml",
    ".agent/supervisor.md",
    "scripts/round.py",
    "scripts/merge_guard.py",
    "scripts/push_branch.py",
    "templates/*",
    "examples/one-round.md",
]
COMPONENTS = {  # optional parts; the Codex skills read the agent files under .claude/agents
    "claude": [".claude/commands/*.md", ".claude/agents/*.md"],
    "codex": [".agents/skills/*/SKILL.md", ".claude/agents/*.md"],
    "supervisor": ["scripts/round_supervisor.py", "scripts/lanes.py", "scripts/loop_models.py"],
}
SHIMMED = COMPONENTS["supervisor"] + ["scripts/merge_guard.py", "scripts/push_branch.py"]
SHIM = '''#!/usr/bin/env python3
"""Installed by Reconcile-loop install.py --shim: runs the shared copy against this project."""
import os
import runpy
import sys
from pathlib import Path

SHARED = Path({shared!r})
if not SHARED.is_file():
    sys.exit(f"{{SHARED}} is missing; reinstall with Reconcile-loop's scripts/install.py --shim")
os.environ["ROUND_SUPERVISOR_ROOT"] = str(Path(__file__).resolve().parents[1])
if __name__ == "__main__":
    runpy.run_path(str(SHARED), run_name="__main__")
'''
RENAMED = {".agent/LICENSE": "LICENSE"}
# Claude Code permission rules for actions the pack already delegates to rounds (merge through the
# guard, push the loop's own branch through push_branch.py), so its approval layer does not ask the
# operator about them. Raw `git push` gets no allow rule: Claude matches rules as prefixes, so any
# pattern would also pass refspecs such as task/x:main. agy and Codex sessions start approval-free
# (loop_models.UNATTENDED) and have no such list here.
SETTINGS = ".claude/settings.json"
DELEGATED = {
    "allow": ["Bash(python3 scripts/merge_guard.py:*)", "Bash(python3 scripts/push_branch.py)"],
    "deny": ["Bash(gh pr merge:*)", "Bash(git push *--force*)", "Bash(git push * -f*)"],
}
IGNORED = [".agent-runs/", "HANDOFF.md", "*.pid", "*.sock"]


def content(source):
    """A pack file's bytes, or a generated shim's."""
    return source if isinstance(source, bytes) else source.read_bytes()


def digest(source):
    return hashlib.sha256(content(source)).hexdigest()


def git(repo, *args):
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
        ).strip()
    except subprocess.CalledProcessError as error:
        raise ValueError(error.stderr.strip() or f"git {args[0]} failed") from None


def local_pack():
    """The pack this file is part of; None when it runs from stdin or from a copy elsewhere."""
    here = Path(globals().get("__file__", "-")).resolve()
    pack = here.parents[1]
    if here.name == "install.py" and (pack / "SPEC.md").is_file():
        return pack
    return None


def fetch(source, ref, into):
    """A shallow clone of the pack at ref (a tag or branch; the default branch when empty)."""
    command = ["git", "clone", "--quiet", "--depth", "1", *(["--branch", ref] if ref else [])]
    try:
        subprocess.run([*command, source, str(into)], check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"cannot fetch {source} {ref or ''}: {error.stderr.strip()}") from None
    if not (into / "SPEC.md").is_file():
        raise ValueError(f"{source} {ref or ''} is not a Reconcile-loop pack")
    return into


def version(pack):
    try:
        return git(pack, "describe", "--tags", "--always", "--dirty")
    except (OSError, ValueError):
        return "unknown"


def sources(pack, components):
    """Map installed relative path to pack source for the core and the chosen components."""
    files = {target: pack / source for target, source in RENAMED.items()}
    for pattern in CORE + [p for name in components for p in COMPONENTS[name]]:
        for path in sorted(pack.glob(pattern)):
            if path.is_file():
                files[path.relative_to(pack).as_posix()] = path
    return files


def plan(repo, files, locked):
    """Return (action, path) pairs; local edits and foreign files are never replaced."""
    actions = []
    for name, source in files.items():
        target = repo / name
        new = digest(source)
        if not target.exists():
            actions.append(("skip-deleted" if name in locked else "add", name))
        elif digest(target) == new:
            actions.append(("same", name))
        elif locked.get(name) == digest(target):
            actions.append(("update", name))
        else:
            actions.append(("conflict", name))
    for name in sorted(set(locked) - set(files)):
        target = repo / name
        if target.exists() and digest(target) == locked[name]:
            actions.append(("remove", name))
        elif target.exists():
            actions.append(("keep-removed", name))
    return actions


def apply(repo, files, locked, actions):
    recorded = {}
    for action, name in actions:
        target = repo / name
        if action in {"add", "update"}:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content(files[name]))
            source = files[name]
            target.chmod(0o755 if isinstance(source, bytes) else source.stat().st_mode & 0o777)
        if action in {"add", "update", "same"}:
            recorded[name] = digest(target)
        elif action == "conflict":
            target.with_name(target.name + ".pack-new").write_bytes(content(files[name]))
            if name in locked:
                recorded[name] = locked[name]
        elif action == "skip-deleted":
            recorded[name] = locked[name]
        elif action == "remove":
            target.unlink()
    return recorded


def delegate(repo, granted, dry_run):
    """Add the DELEGATED rules to the project's Claude settings; return every rule now granted.

    A rule recorded in the lock but missing from the file was removed on purpose and stays out.
    """
    path = repo / SETTINGS
    try:
        settings = json.loads(path.read_text()) if path.exists() else {}
        permissions = settings.setdefault("permissions", {})
        lists = {key: permissions.setdefault(key, []) for key in DELEGATED}
    except (ValueError, AttributeError):
        print(f"keep: {SETTINGS} is not a JSON settings object; add the delegated rules by hand")
        return granted
    added = [(key, rule) for key, rules in DELEGATED.items() for rule in rules
             if rule not in lists[key] and rule not in granted]  # fmt: skip
    for key, rule in added:
        lists[key].append(rule)
    if added:
        print(f"permissions: {SETTINGS} +{len(added)} rules for delegated actions")
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(settings, indent=2) + "\n")
    return sorted({*granted, *(rule for _, rule in added)})


def ignore(repo):
    path = repo / ".gitignore"
    lines = path.read_text().splitlines() if path.exists() else []
    missing = [entry for entry in IGNORED if entry not in lines]
    if missing:
        path.write_text("".join(f"{line}\n" for line in lines + missing))


def install(repo, pack, args, *, source, ref):
    if repo == pack:
        raise ValueError("Target is the pack itself")
    if Path(git(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("Target must be a repository root")
    if not args.dry_run and git(repo, "status", "--porcelain"):
        raise ValueError("Start from a clean checkout")
    lock_path = repo / LOCK
    previous = json.loads(lock_path.read_text()) if lock_path.exists() else {}
    locked = previous.get("files", {})
    chosen = {name for name in COMPONENTS if args.all or getattr(args, name.replace("-", "_"))}
    remembered = previous.get("components", previous.get("runners", []))
    components = sorted(chosen | {name for name in remembered if name in COMPONENTS})
    files = sources(pack, components)
    shim = args.shim or bool(previous.get("shared"))
    if shim:
        if source != "local":
            raise ValueError("--shim needs a local clone of the pack, not --ref or --source")
        if version(pack).endswith("-dirty"):
            raise ValueError(f"{pack} has uncommitted changes; every shimmed project would run them")
        for name in set(SHIMMED) & set(files):
            files[name] = SHIM.format(shared=str(pack / name)).encode()
    actions = plan(repo, files, locked)
    for action, name in actions:
        if action != "same":
            print(f"{action}: {name}")
    granted = previous.get("permissions", [])
    if "claude" in components:
        granted = delegate(repo, granted, args.dry_run)
    if args.dry_run:
        return 0
    recorded = apply(repo, files, locked, actions)
    lock = {"version": 2, "pack": version(pack), "source": source, "ref": ref,
            "components": components, "files": recorded}  # fmt: skip
    if shim:
        lock["shared"] = str(pack / "scripts")
    if granted:
        lock["permissions"] = granted
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
    ignore(repo)
    conflicts = [name for action, name in actions if action == "conflict"]
    if conflicts:
        print(f"Merge {len(conflicts)} *.pack-new file(s) into your version, then delete them.")
    print(f"Installed {lock['pack']}. Next: review and commit, then ask your agent to follow")
    print(".agent/commands/bootstrap.md (/bootstrap in Claude Code, $bootstrap in Codex).")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target", nargs="?", default=".", type=Path, help="project root (.)")
    parser.add_argument("--claude", action="store_true", help="Claude Code commands and agents")
    parser.add_argument("--codex", action="store_true", help="Codex skills and the agents they read")
    parser.add_argument("--supervisor", action="store_true", help="unattended rounds and lanes")
    parser.add_argument("--merge-guard", action="store_true", help=argparse.SUPPRESS)  # now core
    parser.add_argument("--all", action="store_true", help="every component above")
    parser.add_argument("--ref", default="", help="fetch this release tag or branch")
    parser.add_argument("--source", default="", help=f"fetch the pack from here ({SOURCE})")
    parser.add_argument("--dry-run", action="store_true", help="report actions only")
    parser.add_argument("--shim", action="store_true", help="run the scripts from this clone")
    args = parser.parse_args(argv)
    try:
        repo = args.target.resolve()
        pack = None if args.ref or args.source else local_pack()
        if pack is not None:
            return install(repo, pack, args, source="local", ref="")
        with tempfile.TemporaryDirectory(prefix="reconcile-loop-") as tmp:
            source = args.source or SOURCE
            pack = fetch(source, args.ref, Path(tmp) / "pack")
            return install(repo, pack, args, source=source, ref=args.ref)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Cannot install: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

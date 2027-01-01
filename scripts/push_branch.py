#!/usr/bin/env python3
"""Push the current branch, and only it, to the same-named branch on origin; never force.

    python3 scripts/push_branch.py

The one push path agents are allowed without asking (the installer's Claude rules): it takes no
refspec, pushes `refs/heads/<current>` to `refs/heads/<current>` on origin, only for the loop's own
branches (`task/`, `reconcile/`, `records/`), and refuses a non-fast-forward. Run it from the
checkout whose branch it pushes (a lane worktree included). Standard library only.
"""

import argparse
import re
import subprocess
import sys

BRANCH = re.compile(r"(?:task|reconcile|records)/[A-Za-z0-9._/-]+")


def git(*args, check=True):
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if check and done.returncode:
        raise ValueError(done.stderr.strip() or f"git {args[0]} failed")
    return done


def push():
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    if not BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".lock", "/", ".")):
        raise ValueError(f"{branch or 'a detached HEAD'} is not a task/, reconcile/ or records/ branch")
    git("check-ref-format", f"refs/heads/{branch}")
    ref = f"refs/heads/{branch}"
    remote = git("ls-remote", "--exit-code", "origin", ref, check=False)
    if remote.returncode == 0:
        old = remote.stdout.split()[0]
        git("fetch", "--quiet", "origin", ref)
        if git("merge-base", "--is-ancestor", old, "HEAD", check=False).returncode:
            raise ValueError(f"origin {branch} has commits this branch lacks; never forced")
    elif remote.returncode != 2:  # 2: the branch does not exist on origin yet
        raise ValueError(remote.stderr.strip() or "cannot read origin")
    git("push", "--set-upstream", "origin", f"{ref}:{ref}")
    print(f"pushed {branch} to origin")


def main(argv=None):
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    try:
        push()
    except ValueError as error:
        print(f"Cannot push: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

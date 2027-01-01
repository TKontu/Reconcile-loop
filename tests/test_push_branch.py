"""push_branch.py: only the current loop branch, to its namesake on origin, never forced."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "push_branch.py"


class PushBranchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.origin, self.repo = base / "origin.git", base / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True,
                       capture_output=True)  # fmt: skip
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.commit("base")
        self.git("push", "-q", "origin", "main")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def push(self, *args, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.repo, text=True,
                              capture_output=True, check=False)  # fmt: skip
        self.assertEqual(done.returncode == 0, ok, done.stderr)
        return done

    def remote(self, branch):
        return subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "-q", branch],
                              capture_output=True, text=True, check=False).stdout.strip()  # fmt: skip

    def test_pushes_the_current_loop_branch_to_its_namesake(self):
        self.git("switch", "-q", "-c", "task/fix-x")
        self.commit("work")
        self.push()
        self.assertEqual(self.remote("task/fix-x"), self.git("rev-parse", "HEAD"))
        self.commit("more")
        self.push()  # a fast-forward
        self.assertEqual(self.remote("task/fix-x"), self.git("rev-parse", "HEAD"))

    def test_refuses_main_refspecs_and_force(self):
        main = self.remote("main")
        self.commit("local main")
        self.assertIn("not a task/", self.push(ok=False).stderr)
        self.git("switch", "-q", "-c", "feature/x")
        self.push(ok=False)
        self.git("switch", "-q", "-c", "task/x")
        self.push("task/x:main", ok=False)
        self.push("HEAD:refs/heads/main", ok=False)
        self.push("--force", ok=False)
        self.push("+task/x", ok=False)
        self.assertEqual(self.remote("main"), main)
        self.assertEqual(self.remote("task/x"), "")

    def test_refuses_a_non_fast_forward(self):
        self.git("switch", "-q", "-c", "task/x")
        self.commit("first")
        self.push()
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.commit("rewritten")
        self.assertIn("never forced", self.push(ok=False).stderr)
        self.assertNotEqual(self.remote("task/x"), self.git("rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()

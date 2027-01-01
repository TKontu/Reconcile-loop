"""Behavior checks for installing and updating the pack in an adopting repository."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = [
    "SPEC.md",
    ".agent/commands/takeoff.md",
    ".agent/config.example.toml",
    ".agent/LICENSE",
    "scripts/round.py",
    "scripts/merge_guard.py",
    "templates/assignment.md",
    "examples/one-round.md",
]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.pack = base / "pack"
        shutil.copytree(
            ROOT,
            self.pack,
            ignore=shutil.ignore_patterns(".git", ".agent-runs", "__pycache__"),
        )
        self.repo = base / "project"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Project\n")
        (self.repo / ".gitignore").write_text("build/\n")
        self.commit("base")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True
        ).strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def install(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(self.pack / "scripts/install.py"), str(self.repo), *args],
            text=True,
            capture_output=True,
            check=False,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def lock(self):
        return json.loads((self.repo / ".agent/pack.lock").read_text())

    def test_fresh_install_copies_core_and_records_hashes(self):
        self.install()
        for path in CORE:
            self.assertTrue((self.repo / path).is_file(), path)
        self.assertFalse((self.repo / ".claude").exists())
        self.assertFalse((self.repo / ".agents").exists())
        self.assertFalse((self.repo / ".agent/config.toml").exists())
        self.assertEqual((self.repo / "README.md").read_text(), "Project\n")
        lock = self.lock()
        self.assertEqual(lock["components"], [])
        self.assertFalse((self.repo / "scripts/round_supervisor.py").exists())
        self.assertEqual(lock["files"]["SPEC.md"], digest(self.repo / "SPEC.md"))
        ignored = (self.repo / ".gitignore").read_text().splitlines()
        self.assertEqual(ignored[0], "build/")
        self.assertIn(".agent-runs/", ignored)
        self.assertIn("HANDOFF.md", ignored)
        self.assertIn("*.pid", ignored)
        self.assertIn("*.sock", ignored)
        help_text = subprocess.run(
            [sys.executable, str(self.repo / "scripts/round.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(help_text.returncode, 0, help_text.stderr)

    def test_runner_wrappers_are_opt_in_and_remembered(self):
        self.install("--claude", "--codex")
        self.assertTrue((self.repo / ".claude/commands/takeoff.md").is_file())
        self.assertTrue((self.repo / ".agents/skills/reconcile-loop/SKILL.md").is_file())
        self.assertTrue((self.repo / ".agents/skills/takeoff/SKILL.md").is_file())
        self.assertEqual(self.lock()["components"], ["claude", "codex"])
        self.commit("install")
        (self.pack / ".claude/commands/takeoff.md").write_text("new wrapper\n")
        self.install()
        self.assertEqual(
            (self.repo / ".claude/commands/takeoff.md").read_text(), "new wrapper\n"
        )

    def test_claude_settings_get_the_delegated_rules_once_and_keep_removals(self):
        self.install("--codex")
        self.assertFalse((self.repo / ".claude/settings.json").exists())  # no Claude component
        settings = self.repo / ".claude/settings.json"
        settings.write_text(json.dumps({"model": "m", "permissions": {"deny": ["Agent(model:fable)"]}}))
        self.commit("codex")
        self.assertIn("+", self.install("--claude", "--dry-run").stdout)
        self.assertNotIn("merge_guard", settings.read_text())  # a dry run writes nothing
        self.install("--claude")
        data = json.loads(settings.read_text())
        allow, deny = data["permissions"]["allow"], data["permissions"]["deny"]
        self.assertEqual(data["model"], "m")
        self.assertIn("Bash(python3 scripts/merge_guard.py:*)", allow)
        self.assertIn("Bash(python3 scripts/push_branch.py)", allow)
        self.assertFalse([rule for rule in allow if "git push" in rule])  # prefix rules pass refspecs
        self.assertEqual(deny[0], "Agent(model:fable)")
        self.assertIn("Bash(gh pr merge:*)", deny)
        self.assertNotIn(".claude/settings.json", self.lock()["files"])  # merged, not owned
        allow.remove("Bash(python3 scripts/push_branch.py)")
        settings.write_text(json.dumps(data))
        self.commit("operator narrows the rules")
        self.assertNotIn("permissions:", self.install().stdout)
        self.assertNotIn("push_branch", settings.read_text())

    def test_codex_alone_brings_the_agent_files_its_skills_read(self):
        self.install("--codex")
        self.assertTrue((self.repo / ".claude/agents/review-lens.md").is_file())
        self.assertFalse((self.repo / ".claude/commands").exists())

    def test_supervisor_is_opt_in_and_runs_beside_the_core_merge_guard(self):
        self.install("--supervisor")
        scripts = ["round_supervisor.py", "lanes.py", "merge_guard.py"]
        scripts += [s for s in ("loop_models.py",) if (self.pack / "scripts" / s).is_file()]
        for script in scripts:
            path = self.repo / "scripts" / script
            self.assertTrue(path.is_file(), script)
            ran = subprocess.run(
                [sys.executable, str(path), "--help"], capture_output=True, text=True, check=False
            )
            self.assertEqual(ran.returncode, 0, f"{script}: {ran.stderr}")
        self.assertEqual(self.lock()["components"], ["supervisor"])

    def test_the_old_merge_guard_option_and_lock_entry_still_install(self):
        self.install("--merge-guard")
        self.assertTrue((self.repo / "scripts/merge_guard.py").is_file())
        lock = self.lock()
        self.assertEqual(lock["components"], [])
        lock["components"] = ["merge-guard"]
        (self.repo / ".agent/pack.lock").write_text(json.dumps(lock))
        self.commit("install with an old lock")
        self.install()
        self.assertEqual(self.lock()["components"], [])

    def test_shim_mode_runs_one_shared_copy_against_this_project(self):
        (self.repo / ".agent").mkdir()
        (self.repo / ".agent/config.toml").write_text(
            '[supervisor.models.claude]\nplanner = "claude-opus-5-5"\n'
            '[merge_guard]\nmethod = "nope"\n'
        )
        self.commit("config")
        self.install("--supervisor", "--shim")
        shared = self.pack / "scripts"
        self.assertEqual(self.lock()["shared"], str(shared))
        for script in ("round_supervisor.py", "lanes.py", "loop_models.py", "merge_guard.py"):
            shim = (self.repo / "scripts" / script).read_text()
            self.assertIn(str(shared / script), shim)
            self.assertLess(len(shim.splitlines()), 20, script)
            self.assertEqual(self.lock()["files"][f"scripts/{script}"], digest(self.repo / "scripts" / script))
        self.assertEqual(digest(self.repo / "scripts/round.py"), digest(self.pack / "scripts/round.py"))

        def run(script, *args):
            return subprocess.run(
                [sys.executable, str(self.repo / "scripts" / script), *args],
                capture_output=True, text=True, check=False, cwd=self.tmp.name,
            )  # fmt: skip

        shown = run("loop_models.py", "show")  # the project's table, not the pack's
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("claude planner: claude-opus-5-5", shown.stdout)
        (self.repo / ".agent/models.toml").write_text(
            '[supervisor]\nplanner = "codex"\nlane_harnesses = ["codex"]\n'
            '[supervisor.models.codex]\nplanner = "gpt-plan"\nincrement = "gpt-build"\n'
        )
        self.assertEqual(run("loop_models.py", "manager").stdout.strip(), "codex gpt-plan")
        self.assertEqual(run("loop_models.py", "reviewer", "codex").stdout.strip(), "codex gpt-build")
        self.assertNotIn("claude", run("loop_models.py", "show").stdout)
        guarded = run("merge_guard.py", "1", "--head", "a" * 40)  # reads the project's policy
        self.assertEqual(guarded.returncode, 1)
        self.assertIn("method must be one of", guarded.stderr)
        self.assertEqual(run("round_supervisor.py", "--help").returncode, 0)
        self.commit("install")
        self.install()  # a later update remembers the mode
        self.assertIn(str(shared), (self.repo / "scripts/lanes.py").read_text())
        moved = self.pack.with_name("moved")
        self.pack.rename(moved)
        gone = run("lanes.py", "status")
        self.assertEqual(gone.returncode, 1)
        self.assertIn("reinstall", gone.stderr)
        moved.rename(self.pack)

    def test_shim_mode_needs_a_clean_local_pack(self):
        subprocess.run(["git", "-C", str(self.pack), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.pack), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(self.pack), "-c", "user.name=T", "-c", "user.email=t@e.invalid",
             "commit", "-qm", "pack"], check=True,
        )  # fmt: skip
        fetched = self.install("--supervisor", "--shim", "--source", str(self.pack), ok=False)
        self.assertIn("local clone", fetched.stderr)
        (self.pack / "scripts/lanes.py").write_text("# an edit in progress\n")
        failed = self.install("--supervisor", "--shim", ok=False)
        self.assertIn("uncommitted", failed.stderr)
        self.assertFalse((self.repo / "scripts").exists())

    def test_all_installs_every_component(self):
        self.install("--all")
        self.assertEqual(
            self.lock()["components"], ["claude", "codex", "supervisor"]
        )

    def test_an_old_lock_with_runners_is_read_as_components(self):
        self.install("--claude")
        lock = self.lock()
        lock["runners"] = lock.pop("components")
        (self.repo / ".agent/pack.lock").write_text(json.dumps(lock))
        self.commit("install with an old lock")
        self.install()
        self.assertEqual(self.lock()["components"], ["claude"])

    def test_one_command_fetches_a_pinned_release_when_run_from_stdin(self):
        def pack_git(*args):
            subprocess.run(["git", "-C", str(self.pack), *args], check=True, capture_output=True)

        pack_git("init", "-q", "-b", "main")
        pack_git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", "-A")
        pack_git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "v")
        pack_git("tag", "v9.9.9")
        (self.pack / "SPEC.md").write_text("after the release\n")
        pack_git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qam", "n")
        script = (self.pack / "scripts/install.py").read_text()
        ran = subprocess.run(
            [sys.executable, "-", ".", "--source", str(self.pack), "--ref", "v9.9.9"],
            input=script, cwd=self.repo, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertNotEqual((self.repo / "SPEC.md").read_text(), "after the release\n")
        lock = self.lock()
        self.assertEqual((lock["pack"], lock["ref"]), ("v9.9.9", "v9.9.9"))
        self.assertEqual(lock["source"], str(self.pack))

    def test_a_ref_that_does_not_exist_is_refused_and_writes_nothing(self):
        subprocess.run(["git", "-C", str(self.pack), "init", "-q"], check=True)
        bad = self.install("--source", str(self.pack), "--ref", "no-such-ref", ok=False)
        self.assertIn("Cannot install", bad.stderr)
        self.assertFalse((self.repo / ".agent").exists())

    def test_installed_links_resolve(self):
        self.install("--all")
        for file in self.repo.rglob("*.md"):
            if ".git" in file.relative_to(self.repo).parts:
                continue
            for target in re.findall(r"\]\(([^)]+)\)", file.read_text()):
                if "://" in target or target.startswith("#"):
                    continue
                if file.name == "README.md" and file.parent == self.repo:
                    continue
                self.assertTrue(
                    (file.parent / target.split("#")[0]).is_file(),
                    f"{file.relative_to(self.repo)}: {target}",
                )

    def test_update_replaces_unmodified_and_preserves_local_edits(self):
        self.install()
        (self.repo / "SPEC.md").write_text("local protocol edit\n")
        self.commit("install and adapt")
        (self.pack / "SPEC.md").write_text("upstream protocol\n")
        (self.pack / "templates/item.md").write_text("upstream item\n")
        result = self.install()
        self.assertEqual((self.repo / "SPEC.md").read_text(), "local protocol edit\n")
        self.assertEqual(
            (self.repo / "SPEC.md.pack-new").read_text(), "upstream protocol\n"
        )
        self.assertEqual((self.repo / "templates/item.md").read_text(), "upstream item\n")
        self.assertIn("SPEC.md", result.stdout)
        self.assertEqual(
            self.lock()["files"]["templates/item.md"],
            digest(self.repo / "templates/item.md"),
        )

    def test_existing_project_file_is_not_overwritten(self):
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/round.py").write_text("project script\n")
        self.commit("own script")
        self.install()
        self.assertEqual((self.repo / "scripts/round.py").read_text(), "project script\n")
        self.assertTrue((self.repo / "scripts/round.py.pack-new").is_file())
        self.assertNotIn("scripts/round.py", self.lock()["files"])

    def test_removed_pack_file_is_deleted_only_when_unmodified(self):
        self.install()
        (self.repo / "templates/handoff.md").write_text("kept locally\n")
        self.commit("install")
        (self.pack / "templates/item.md").unlink()
        (self.pack / "templates/handoff.md").unlink()
        self.install()
        self.assertFalse((self.repo / "templates/item.md").exists())
        self.assertEqual((self.repo / "templates/handoff.md").read_text(), "kept locally\n")
        self.assertNotIn("templates/item.md", self.lock()["files"])

    def test_locally_deleted_file_stays_deleted_across_updates(self):
        self.install()
        (self.repo / "examples/one-round.md").unlink()
        self.commit("drop example")
        self.install()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.install()
        self.assertFalse((self.repo / "examples/one-round.md").exists())

    def test_dirty_checkout_dry_run_and_self_target_are_refused_or_inert(self):
        (self.repo / "README.md").write_text("dirty\n")
        rejected = self.install(ok=False)
        self.assertIn("clean", rejected.stderr)
        self.assertFalse((self.repo / ".agent").exists())
        self.install("--dry-run")
        self.git("checkout", "--", "README.md")
        planned = self.install("--dry-run")
        self.assertIn("SPEC.md", planned.stdout)
        self.assertFalse((self.repo / ".agent").exists())
        self.assertEqual(self.git("status", "--porcelain"), "")
        own = subprocess.run(
            [sys.executable, str(self.pack / "scripts/install.py"), str(self.pack)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(own.returncode, 0)


if __name__ == "__main__":
    unittest.main()

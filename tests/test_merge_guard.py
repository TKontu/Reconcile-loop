"""Optional merge guard: merge one reviewed PR only at its reviewed head, never operator-owned paths."""

import dataclasses
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("merge_guard", ROOT / "scripts" / "merge_guard.py")
mg = importlib.util.module_from_spec(_spec)
sys.modules["merge_guard"] = mg
_spec.loader.exec_module(mg)

HEAD = "a" * 40
POLICY = mg.Policy(branch="main", method="squash", operator_paths=("docs/decisions/*", ".claude/*"))


class FakeGh:
    """Answers `gh pr view` and the paginated PR files API; records every call."""

    def __init__(self, files=("src/app.py",), **pr):
        self.pr = {
            "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
            "headRefOid": HEAD, "baseRefName": "main", "changedFiles": len(files), **pr,
        }  # fmt: skip
        self.files = list(files)
        self.calls = []
        self.merged = False
        self.merge_rc = 0

    def __call__(self, cmd):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(dict(self.pr, state="MERGED" if self.merged else self.pr["state"]))
        if cmd[:3] == ["gh", "pr", "diff"]:
            return 1, "HTTP 406: the diff exceeded the maximum number of lines (20000)"
        if cmd[:2] == ["gh", "api"]:
            return 0, "\n".join(self.files)
        if cmd[:3] == ["gh", "pr", "merge"]:
            self.merged = self.merge_rc == 0
            return self.merge_rc, "" if self.merge_rc == 0 else "boom"
        return 1, "unexpected"

    def merges(self):
        return [c for c in self.calls if c[:3] == ["gh", "pr", "merge"]]


class GuardTests(unittest.TestCase):
    def test_model_file_uses_normal_merge_but_config_and_project_locks_still_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = mg.load_policy(root)
            model = ".agent/models.toml"
            self.assertEqual(self.guard(FakeGh([model]), policy=policy), 0)
            self.assertEqual(self.guard(FakeGh([model, ".agent/config.toml"]), policy=policy), 1)
            (root / ".agent").mkdir()
            (root / ".agent/config.toml").write_text('[merge_guard]\noperator_paths = [".agent"]')
            self.assertEqual(self.guard(FakeGh([model]), policy=mg.load_policy(root)), 1)

    def guard(self, gh, head=HEAD, policy=POLICY):
        return mg.guard(7, head, run=gh, policy=policy)

    def test_merges_the_reviewed_head_with_the_configured_method_and_confirms_it(self):
        gh = FakeGh()
        self.assertEqual(self.guard(gh), 0)
        [merge] = gh.merges()
        self.assertEqual(merge[merge.index("--match-head-commit") + 1], HEAD)
        self.assertIn("--squash", merge)
        self.assertEqual(gh.calls[-1][:3], ["gh", "pr", "view"])  # merge state re-read

    def test_refuses_unsafe_prs_without_merging(self):
        cases = [
            {"headRefOid": "b" * 40}, {"mergeable": "CONFLICTING"}, {"mergeable": "UNKNOWN"},
            {"isDraft": True}, {"state": "CLOSED"}, {"baseRefName": "feature"},
        ]  # fmt: skip
        for pr in cases:
            with self.subTest(pr):
                gh = FakeGh(**pr)
                self.assertEqual(self.guard(gh), 1)
                self.assertEqual(gh.merges(), [])

    def test_leaves_operator_owned_paths_to_the_operator(self):
        for path in ("docs/decisions/0003.md", ".claude/settings.json"):
            with self.subTest(path):
                gh = FakeGh(files=["src/app.py", path])
                self.assertEqual(self.guard(gh), 1)
                self.assertEqual(gh.merges(), [])

    def test_reads_every_changed_file_not_a_capped_list(self):
        files = [f"src/m{i}.py" for i in range(150)] + [".claude/settings.json"]
        gh = FakeGh(files=files)
        self.assertEqual(self.guard(gh), 1)
        [call] = [c for c in gh.calls if c[:2] == ["gh", "api"]]
        self.assertIn("--paginate", call)
        self.assertIn("repos/{owner}/{repo}/pulls/7/files", call)

    def test_a_diff_too_large_for_gh_pr_diff_still_merges(self):
        gh = FakeGh(files=[f"runs/{i}.csv" for i in range(200)])  # `gh pr diff` answers HTTP 406
        self.assertEqual(self.guard(gh), 0)

    def test_an_incomplete_or_uncounted_file_list_refuses(self):
        for count in (3001, None):  # the files API stops at 3000 without an error
            with self.subTest(count):
                gh = FakeGh(files=["src/app.py"], changedFiles=count)
                self.assertEqual(self.guard(gh), 1)
                self.assertEqual(gh.merges(), [])

    def test_requires_a_full_head_sha(self):
        gh = FakeGh()
        self.assertEqual(self.guard(gh, head="abc123"), 2)
        self.assertEqual(gh.calls, [])

    def test_a_failed_merge_is_reported_as_not_merged(self):
        gh = FakeGh()
        gh.merge_rc = 1
        self.assertEqual(self.guard(gh), 1)


class CiTests(unittest.TestCase):
    def test_failed_or_unfinished_ci_refuses_and_passed_or_absent_does_not(self):
        cases = {
            "failure": ([{"name": "test", "conclusion": "FAILURE"}], 1),
            "status error": ([{"__typename": "StatusContext", "context": "ci", "state": "ERROR"}], 1),
            "in progress": ([{"name": "test", "conclusion": None, "status": "IN_PROGRESS"}], 1),
            "queued": ([{"name": "test", "conclusion": "", "status": "QUEUED"}], 1),
            "status pending": ([{"__typename": "StatusContext", "context": "ci", "state": "PENDING"}], 1),
            "passed": ([{"name": "test", "conclusion": "SUCCESS", "status": "COMPLETED"}], 0),
            "skipped": ([{"name": "test", "conclusion": "SKIPPED", "status": "COMPLETED"}], 0),
            "status passed": ([{"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}], 0),
            "none": ([], 0),
        }
        for label, (rollup, rc) in cases.items():
            with self.subTest(label):
                gh = FakeGh(statusCheckRollup=rollup)
                self.assertEqual(mg.guard(7, HEAD, run=gh, policy=POLICY), rc)
                self.assertEqual(bool(gh.merges()), rc == 0)

    def test_allow_pending_lets_unfinished_ci_through_but_never_a_failure(self):
        lenient = dataclasses.replace(POLICY, allow_pending=True)
        running = [{"name": "test", "conclusion": None, "status": "IN_PROGRESS"}]
        self.assertEqual(mg.guard(7, HEAD, run=FakeGh(statusCheckRollup=running), policy=lenient), 0)
        failed = [{"name": "test", "conclusion": "FAILURE", "status": "COMPLETED"}]
        self.assertEqual(mg.guard(7, HEAD, run=FakeGh(statusCheckRollup=failed), policy=lenient), 1)


class LedgerTests(unittest.TestCase):
    """`require_result`: a passing local-gate result at the reviewed head, or reconcile evidence."""

    POLICY = mg.Policy(
        branch="main", method="merge", operator_paths=(".claude/*",), require_result=True,
        gate=("unittest",), record_paths=("todo.md", "docs/runs/*"),
    )  # fmt: skip

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Path(tmp.name) / ".agent-runs"

    def checks(self, status="passed", command="python3 -m unittest discover -s tests"):
        return [{"command": [command], "status": status}]

    def result(self, checks, head=HEAD, round_id="R1"):
        root = self.ledger / round_id
        (root / "results").mkdir(parents=True, exist_ok=True)
        (root / "results" / "A1.json").write_text(json.dumps({"head_sha": head, "checks": checks}))
        manifest = {"version": 1, "id": round_id, "assignments": {"A1": {"results": ["results/A1.json"]}}}
        (root / "round.json").write_text(json.dumps(manifest))

    def reconcile(self, checks, head=HEAD):
        root = self.ledger / "R2"
        root.mkdir(parents=True, exist_ok=True)
        data = {"head_sha": head, "checks": checks}
        (root / f"reconcile-{head[:12]}.json").write_text(json.dumps(data))

    def guard(self, gh):
        return mg.guard(7, HEAD, run=gh, policy=self.POLICY, ledger=self.ledger)

    def test_a_passing_complete_result_at_the_head_allows_the_merge(self):
        self.result(self.checks())
        self.assertEqual(self.guard(FakeGh()), 0)

    def test_a_missing_failed_or_incomplete_result_refuses(self):
        cases = {
            "none": None,
            "failed": self.checks(status="failed"),
            "missing gate": self.checks(command="ruff check ."),
            "other head": "other",
        }
        for label, checks in cases.items():
            with self.subTest(label):
                self.setUp()
                if checks == "other":
                    self.result(self.checks(), head="b" * 40)
                elif checks is not None:
                    self.result(checks)
                gh = FakeGh()
                self.assertEqual(self.guard(gh), 1)
                self.assertEqual(gh.merges(), [])

    def test_a_records_only_pr_may_merge_on_reconcile_evidence(self):
        self.reconcile(self.checks())
        self.assertEqual(self.guard(FakeGh(files=("todo.md", "docs/runs/R2.md"))), 0)

    def test_reconcile_evidence_does_not_cover_other_files_or_a_failed_gate(self):
        self.reconcile(self.checks())
        self.assertEqual(self.guard(FakeGh(files=("todo.md", "src/app.py"))), 1)
        self.setUp()
        self.reconcile(self.checks(status="failed"))
        self.assertEqual(self.guard(FakeGh(files=("todo.md",))), 1)

    def test_without_require_result_the_ledger_is_not_read(self):
        self.assertEqual(mg.guard(7, HEAD, run=FakeGh(), policy=POLICY, ledger=self.ledger), 0)


class PolicyTests(unittest.TestCase):
    def config(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if text is not None:
            (root / ".agent").mkdir()
            (root / ".agent" / "config.toml").write_text(text)
        return root

    def test_by_default_only_the_guard_and_permission_files_are_operator_owned(self):
        root = self.config(
            '[project]\narchitecture = "docs/arch.md"\ndecisions = "docs/decisions"\n'
            'default_branch = "trunk"\n'
        )
        policy = mg.load_policy(root)
        self.assertEqual((policy.branch, policy.method), ("trunk", "merge"))
        self.assertEqual(policy.operator_paths, mg.ALWAYS)
        for path in (".agent/config.toml", ".claude/settings.json", "scripts/merge_guard.py"):
            self.assertTrue(mg.owned(path, policy.operator_paths), path)
        for path in ("docs/arch.md", "docs/decisions/0001.md", "src/app.py"):  # plan detours merge
            self.assertFalse(mg.owned(path, policy.operator_paths), path)

    def test_the_example_config_delegates_merges_to_the_guard(self):
        example = (ROOT / ".agent" / "config.example.toml").read_text()
        policy = mg.load_policy(self.config(example))
        self.assertEqual(policy.operator_paths, mg.ALWAYS)
        self.assertIn("merge_guard.py", mg.tomllib.loads(example)["policy"]["merge_authority"])

    def test_configured_paths_and_method_are_used(self):
        root = self.config(
            '[merge_guard]\nmethod = "squash"\noperator_paths = ["SECURITY.md"]\n'
        )
        policy = mg.load_policy(root)
        self.assertEqual(policy.method, "squash")
        self.assertTrue(mg.owned("SECURITY.md", policy.operator_paths))
        self.assertTrue(mg.owned("scripts/merge_guard.py", policy.operator_paths))  # always

    def test_an_unreadable_config_or_bad_method_fails_closed(self):
        for text in ("[project\n", '[merge_guard]\nmethod = "force"\n',
                     '[merge_guard]\noperator_paths = "x"\n',
                     '[merge_guard]\nallow_pending = "yes"\n'):  # fmt: skip
            with self.subTest(text):
                with self.assertRaises(mg.GuardError):
                    mg.load_policy(self.config(text))

    def test_the_local_gate_rule_is_read_from_config(self):
        root = self.config(
            '[merge_guard]\nrequire_result = true\ngate = ["pytest"]\nrecord_paths = ["todo.md"]\n'
        )
        policy = mg.load_policy(root)
        self.assertEqual(
            (policy.require_result, policy.gate, policy.record_paths),
            (True, ("pytest",), ("todo.md",)),
        )
        for text in ('[merge_guard]\nrequire_result = "yes"\n', '[merge_guard]\ngate = "pytest"\n'):
            with self.subTest(text):
                with self.assertRaises(mg.GuardError):
                    mg.load_policy(self.config(text))

    def test_no_config_uses_the_built_in_defaults(self):
        policy = mg.load_policy(self.config(None))
        self.assertEqual(policy.branch, "main")
        self.assertTrue(mg.owned(".agent/config.toml", policy.operator_paths))


if __name__ == "__main__":
    unittest.main()

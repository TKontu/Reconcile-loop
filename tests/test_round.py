"""Behavior checks for the local, single-coordinator round ledger."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "round.py"


class RoundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / ".gitignore").write_text(".agent-runs/\nHANDOFF.md\n")
        (self.repo / "README.md").write_text("Example\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.spec = self.repo / ".agent-runs" / "input.md"
        self.spec.parent.mkdir()
        self.spec.write_text("Document the approved behavior. Check whitespace.\n")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True
        ).strip()

    def cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), *args],
            text=True,
            capture_output=True,
            check=False,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def start(self):
        self.cli("init", "R1", "--base", "main")
        self.cli(
            "assign",
            "R1",
            "A1",
            "--item",
            "TASK-1",
            "--branch",
            "docs/task",
            "--spec",
            str(self.spec),
        )

    def manifest(self):
        return json.loads((self.repo / ".agent-runs/R1/round.json").read_text())

    def submit(self, **changes):
        assignment = self.manifest()["assignments"]["A1"]
        data = {
            "assignment": "A1",
            "base_sha": self.base,
            "packet_sha256": assignment["packet_sha256"],
            "head_sha": self.base,
            "pr": "https://example.invalid/pull/1",
            "checks": [
                {
                    "command": ["git", "diff", "--check"],
                    "status": "passed",
                    "evidence": "PR check at the submitted head",
                }
            ],
        }
        data.update(changes)
        path = self.repo / ".agent-runs/result.json"
        path.write_text(json.dumps(data))
        return path

    def blocked_result(self, reason="Required fixture is missing"):
        path = self.submit(status="blocked", reason=reason)
        data = json.loads(path.read_text())
        for key in ("head_sha", "pr", "checks"):
            del data[key]
        path.write_text(json.dumps(data))
        return path

    def handoff(self, sha=None):
        return (
            "# Handoff\nGenerated-UTC: 2026-10-09T10:00:00Z\n"
            f"Main-SHA: {sha or self.base}\n\n"
            "## Round delta\nTASK-1 reconciled in the backlog.\n\n"
            "## Open work\nNone.\n\n"
            "## Next action\nRead the backlog and select executable work.\n"
        )

    GATE = ["python3 -m unittest discover -s tests && git diff --check"]

    def gate_result(self, head, checks=None):
        data = {
            "status": "result-ready",
            "head_sha": head,
            "checks": checks
            if checks is not None
            else [{"command": self.GATE, "status": "passed", "evidence": "local gate"}],
        }
        path = self.repo / ".agent-runs/gate.json"
        path.write_text(json.dumps(data))
        return path

    def test_reconcile_result_stores_passing_gate_evidence_by_head(self):
        self.start()
        head = "c" * 40  # need not equal the round base
        self.cli("reconcile-result", "R1", "--head", head, "--result", str(self.gate_result(head)))
        stored = json.loads((self.repo / f".agent-runs/R1/reconcile-{head[:12]}.json").read_text())
        self.assertEqual(stored["head_sha"], head)
        self.assertEqual(stored["checks"][0]["status"], "passed")

    def test_reconcile_result_rejects_unpassed_or_mismatched_gate(self):
        self.start()
        head = "c" * 40
        cases = {
            "skipped": [{"command": self.GATE, "status": "skipped", "evidence": "x"}],
            "empty": [],
        }
        for label, checks in cases.items():
            with self.subTest(label):
                path = self.gate_result(head, checks)
                self.cli("reconcile-result", "R1", "--head", head, "--result", str(path), ok=False)
        short = self.gate_result("abc")
        self.cli("reconcile-result", "R1", "--head", "abc", "--result", str(short), ok=False)
        other = self.gate_result("d" * 40)
        self.cli("reconcile-result", "R1", "--head", head, "--result", str(other), ok=False)
        self.assertEqual(list((self.repo / ".agent-runs/R1").glob("reconcile-*")), [])

    def test_close_rejects_incomplete_handoff_without_closing_round(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        valid = self.handoff()
        invalid = [
            (f"Main-SHA: {self.base}\n", "Generated-UTC"),
            (valid.replace("Generated-UTC: 2026-10-09T10:00:00Z\n", ""), "Generated-UTC"),
            (valid.replace("2026-10-09", "2026-02-30"), "Generated-UTC"),
            (valid.replace("10:00:00Z", "10:00:00+00:00"), "Generated-UTC"),
        ]
        for heading, body in (
            ("Round delta", "TASK-1 reconciled in the backlog."),
            ("Open work", "None."),
            ("Next action", "Read the backlog and select executable work."),
        ):
            invalid.extend([
                (valid.replace(f"## {heading}", f"## Other {heading}"), heading),
                (valid.replace(body, ""), heading),
                (valid.replace(body, "<!-- Fill this in -->"), heading),
                (valid.replace(body, "<Fill this in>"), heading),
            ])
        ledger = self.repo / ".agent-runs/R1/round.json"
        original = ledger.read_text()
        for handoff, diagnostic in invalid:
            ledger.write_text(original)
            with self.subTest(handoff=handoff):
                (self.repo / "HANDOFF.md").write_text(handoff)
                rejected = self.cli(
                    "close", "R1", "--main", "main", "--reconciliation", "README.md",
                    "--handoff", "HANDOFF.md", "--evidence", "Final checks passed", ok=False,
                )
                self.assertIn(diagnostic, rejected.stderr)
                self.assertEqual(self.manifest()["state"], "open")

    def test_check_handoff_validates_shape_without_a_round(self):
        path = self.repo / "HANDOFF.md"
        path.write_text(self.handoff())
        self.cli("check-handoff", str(path))
        self.assertFalse((self.repo / ".agent-runs/R1").exists())
        template = Path(__file__).resolve().parents[1] / "templates/handoff.md"
        self.assertIn("Generated-UTC", self.cli("check-handoff", str(template), ok=False).stderr)
        path.write_text(self.handoff(sha="abc"))
        self.assertIn("Main-SHA", self.cli("check-handoff", str(path), ok=False).stderr)

    def test_close_rejects_unfilled_handoff_template_sections(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        template = (Path(__file__).resolve().parents[1] / "templates/handoff.md").read_text()
        (self.repo / "HANDOFF.md").write_text(
            template.replace("<timestamp>", "2026-10-09T10:00:00Z").replace(
                "<full final main SHA>", self.base
            )
        )
        rejected = self.cli(
            "close", "R1", "--main", "main", "--reconciliation", "README.md",
            "--handoff", "HANDOFF.md", "--evidence", "Final checks passed", ok=False,
        )
        self.assertIn("Round delta", rejected.stderr)
        self.assertEqual(self.manifest()["state"], "open")

    def test_close_accepts_autolink_as_section_content(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        (self.repo / "HANDOFF.md").write_text(
            self.handoff().replace(
                "Read the backlog and select executable work.",
                "<https://example.invalid/project/issues/2>",
            )
        )
        self.cli(
            "close", "R1", "--main", "main", "--reconciliation", "README.md",
            "--handoff", "HANDOFF.md", "--evidence", "Final checks passed",
        )
        self.assertEqual(self.manifest()["state"], "closed")

    def test_close_preserves_handoff_size_limits(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        for extra in ("\n" * 51, "word " * 501):
            with self.subTest(extra=extra):
                (self.repo / "HANDOFF.md").write_text(self.handoff() + extra)
                rejected = self.cli(
                    "close", "R1", "--main", "main", "--reconciliation", "README.md",
                    "--handoff", "HANDOFF.md", "--evidence", "Final checks passed", ok=False,
                )
                self.assertIn("too long", rejected.stderr)
                self.assertEqual(self.manifest()["state"], "open")

    def test_blocked_result_needs_no_pr_and_keeps_round_open(self):
        self.start()
        self.cli("record", "R1", "--result", str(self.blocked_result()))
        status = json.loads(self.cli("status", "R1").stdout)
        assignment = status["assignments"]["A1"]
        self.assertEqual(assignment["state"], "blocked")
        saved = json.loads(
            (self.repo / ".agent-runs/R1" / assignment["results"][-1]).read_text()
        )
        self.assertEqual(saved["reason"], "Required fixture is missing")
        self.assertNotIn("pr", saved)
        self.cli("init", "R2", "--base", "main", ok=False)
        self.cli(
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            "README.md",
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "checks",
            ok=False,
        )

    def test_blocked_result_requires_reason(self):
        self.start()
        for reason in (None, "", " "):
            path = self.blocked_result(reason)
            if reason is None:
                data = json.loads(path.read_text())
                del data["reason"]
                path.write_text(json.dumps(data))
            rejected = self.cli("record", "R1", "--result", str(path), ok=False)
            self.assertIn("reason", rejected.stderr)
        self.assertEqual(self.manifest()["assignments"]["A1"]["results"], [])

    def test_blocked_result_invalidates_older_candidate_and_can_resume(self):
        self.start()
        self.cli("record", "R1", "--result", str(self.submit()))
        self.cli("record", "R1", "--result", str(self.blocked_result()))
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "merged",
            "--head",
            self.base,
            "--merge",
            self.base,
            "--evidence",
            "Old candidate review",
            ok=False,
        )
        self.cli("record", "R1", "--result", str(self.submit(status="result-ready")))
        assignment = self.manifest()["assignments"]["A1"]
        self.assertEqual(assignment["state"], "result-ready")
        self.assertEqual(len(assignment["results"]), 3)
        blocked = json.loads(
            (self.repo / ".agent-runs/R1" / assignment["results"][1]).read_text()
        )
        self.assertEqual(blocked["status"], "blocked")

    def test_blocked_assignment_can_cancel_but_not_reopen(self):
        self.start()
        path = self.blocked_result()
        self.cli("record", "R1", "--result", str(path))
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "cancelled",
            "--evidence",
            "Worker stopped",
        )
        self.cli("record", "R1", "--result", str(path), ok=False)
        self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "cancelled")

    def test_unknown_result_status_is_rejected(self):
        self.start()
        self.cli(
            "record", "R1", "--result", str(self.submit(status="ready-ish")), ok=False
        )
        self.assertEqual(self.manifest()["assignments"]["A1"]["results"], [])

    def test_init_pins_base_and_status_is_read_only(self):
        self.cli("init", "R1", "--base", "main")
        self.assertEqual(self.manifest()["base_sha"], self.base)
        before = self.manifest()
        self.cli("status", "R1")
        self.assertEqual(self.manifest(), before)

    def test_second_round_requires_reconciliation(self):
        self.cli("init", "R1", "--base", "main")
        self.cli("init", "R2", "--base", "main", ok=False)
        self.assertFalse((self.repo / ".agent-runs/R2").exists())

    def test_assignment_is_bound_and_cannot_be_overwritten(self):
        self.start()
        a = self.manifest()["assignments"]["A1"]
        packet = self.repo / ".agent-runs/R1" / a["packet"]
        self.assertEqual(
            a["packet_sha256"], hashlib.sha256(packet.read_bytes()).hexdigest()
        )
        self.cli(
            "assign",
            "R1",
            "A1",
            "--item",
            "TASK-2",
            "--branch",
            "docs/other",
            "--spec",
            str(self.spec),
            ok=False,
        )
        self.assertIn("Document the approved behavior.", packet.read_text())

    def test_duplicate_item_or_branch_is_rejected(self):
        self.start()
        for item, branch in [("TASK-1", "docs/new"), ("TASK-2", "docs/task")]:
            self.cli(
                "assign",
                "R1",
                "A2",
                "--item",
                item,
                "--branch",
                branch,
                "--spec",
                str(self.spec),
                ok=False,
            )

    def test_cancelled_item_can_be_reassigned_without_reusing_branch(self):
        self.start()
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "cancelled",
            "--evidence",
            "Scope revised; worker stopped",
        )
        self.cli(
            "assign",
            "R1",
            "A2",
            "--item",
            "TASK-1",
            "--branch",
            "docs/revised",
            "--spec",
            str(self.spec),
        )
        self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "cancelled")
        self.assertEqual(self.manifest()["assignments"]["A2"]["state"], "assigned")

    def test_packet_tampering_is_rejected(self):
        self.start()
        result = self.submit()
        packet = (
            self.repo
            / ".agent-runs/R1"
            / self.manifest()["assignments"]["A1"]["packet"]
        )
        packet.write_text("changed scope")
        self.cli("record", "R1", "--result", str(result), ok=False)

    def test_wrong_result_identity_is_rejected(self):
        self.start()
        for changes in [
            {"assignment": "A2"},
            {"base_sha": "f" * 40},
            {"packet_sha256": "f" * 64},
            {"head_sha": "abc"},
            {"checks": []},
        ]:
            result = self.submit(**changes)
            self.cli("record", "R1", "--result", str(result), ok=False)
        self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "assigned")

    def test_results_are_retained_and_new_head_needs_new_review(self):
        self.start()
        self.cli("record", "R1", "--result", str(self.submit()))
        changed = self.submit(head_sha="3" * 40)
        self.cli("record", "R1", "--result", str(changed))
        self.assertEqual(
            len(list((self.repo / ".agent-runs/R1/results").glob("*.json"))), 2
        )
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "merged",
            "--head",
            self.base,
            "--merge",
            self.base,
            "--evidence",
            "reviewed old head",
            ok=False,
        )

    def test_failed_or_skipped_checks_do_not_resolve_as_merged(self):
        self.start()
        for status in ["failed", "skipped", "unavailable"]:
            result = self.submit(
                checks=[{"command": ["test"], "status": status, "evidence": "log"}]
            )
            self.cli("record", "R1", "--result", str(result))
            self.cli(
                "resolve",
                "R1",
                "A1",
                "--outcome",
                "merged",
                "--head",
                self.base,
                "--merge",
                self.base,
                "--evidence",
                "review",
                ok=False,
            )

    def resolve_merged(self, *extra, ok=True):
        return self.cli(
            "resolve", "R1", "A1", "--outcome", "merged", "--head", self.base,
            "--merge", self.base, "--evidence", "review", *extra, ok=ok,
        )

    def test_optional_check_may_be_skipped_with_its_reason_recorded(self):
        for required, flags, waiver in (
            (False, (), "result required:false"),
            (True, ("--optional", "gpu-test"), "resolve --optional gpu-test"),
        ):
            for status in ("skipped", "unavailable"):
                with self.subTest(waiver=waiver, status=status):
                    self.setUp()
                    self.start()
                    check = {"command": ["gpu-test", "-q"], "status": status,
                             "evidence": "no GPU here", "required": required}  # fmt: skip
                    self.cli("record", "R1", "--result", str(self.submit(checks=[check])))
                    self.resolve_merged(*flags)
                    assignment = self.manifest()["assignments"]["A1"]
                    self.assertEqual(assignment["state"], "merged")
                    self.assertEqual(
                        assignment["optional_skipped"],
                        [{"command": ["gpu-test", "-q"], "status": status,
                          "reason": "no GPU here", "waived_by": waiver}],
                    )  # fmt: skip
                    self.assertNotIn("partial", assignment)

    def test_optional_never_covers_a_failure_or_another_check(self):
        self.start()
        failed = {"command": ["gpu-test"], "status": "failed", "evidence": "log", "required": False}
        self.cli("record", "R1", "--result", str(self.submit(checks=[failed])))
        self.resolve_merged("--optional", "gpu-test", ok=False)
        skipped = {"command": ["unit"], "status": "skipped", "evidence": "log"}
        self.cli("record", "R1", "--result", str(self.submit(checks=[skipped])))
        self.resolve_merged("--optional", "gpu-test", ok=False)
        self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "result-ready")

    def test_accepted_failure_needs_ruling_and_follow_up_and_stays_failed(self):
        self.start()
        failed = {"command": ["accuracy"], "status": "failed", "evidence": "4.2 % against 2 %"}
        self.cli("record", "R1", "--result", str(self.submit(checks=[failed])))
        accept = ("--accept-failed", "accuracy")
        for flags in (
            (), accept, (*accept, "--ruling", "D-7"), (*accept, "--follow-up", "TASK-9"),
            (*accept, "--ruling", " ", "--follow-up", "TASK-9"),
            ("--accept-failed", "other", "--ruling", "D-7", "--follow-up", "TASK-9"),
        ):  # fmt: skip
            with self.subTest(flags):
                self.resolve_merged(*flags, ok=False)
                self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "result-ready")
        self.resolve_merged(*accept, "--ruling", "D-7", "--follow-up", "TASK-9")
        assignment = self.manifest()["assignments"]["A1"]
        self.assertEqual((assignment["state"], assignment["partial"]), ("merged", True))
        self.assertEqual(
            assignment["failed_accepted"],
            [{"command": ["accuracy"], "status": "failed", "evidence": "4.2 % against 2 %",
              "accepted_by_ruling": "D-7", "follow_up": "TASK-9"}],
        )  # fmt: skip

    def test_accept_failed_does_not_cover_a_skipped_check(self):
        self.start()
        skipped = {"command": ["accuracy"], "status": "skipped", "evidence": "no data"}
        self.cli("record", "R1", "--result", str(self.submit(checks=[skipped])))
        self.resolve_merged(
            "--accept-failed", "accuracy", "--ruling", "D-7", "--follow-up", "TASK-9", ok=False
        )

    def test_result_may_be_pinned_at_a_descendant_of_the_round_base(self):
        self.start()
        self.git("commit", "-q", "--allow-empty", "-m", "main moved on")
        later = self.git("rev-parse", "HEAD")
        self.cli("record", "R1", "--result", str(self.submit(base_sha=later)))
        self.resolve_merged()
        self.assertEqual(self.manifest()["assignments"]["A1"]["state"], "merged")

    def test_result_base_must_descend_from_the_round_base(self):
        self.git("commit", "-q", "--allow-empty", "-m", "round base")
        older = self.base
        self.start()
        self.git("checkout", "-q", "-b", "side", older)
        self.git("commit", "-q", "--allow-empty", "-m", "sibling")
        sibling = self.git("rev-parse", "HEAD")
        for base in (older, sibling, "side", None):
            with self.subTest(base):
                rejected = self.cli(
                    "record", "R1", "--result", str(self.submit(base_sha=base)), ok=False
                )
                self.assertIn("base mismatch", rejected.stderr)

    def test_close_rejects_unresolved_work(self):
        self.start()
        self.cli(
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            "README.md",
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "checks",
            ok=False,
        )

    def test_cancel_reconcile_then_next_round(self):
        self.start()
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "cancelled",
            "--evidence",
            "Worker stopped; task returned to ready in the registry.",
        )
        self.cli("init", "R2", "--base", "main", ok=False)
        (self.repo / "reconcile.md").write_text(
            "TASK-1 returned to ready. No behavior changed.\n"
        )
        self.git("add", "reconcile.md")
        self.git("commit", "-qm", "reconcile cancelled assignment")
        final_sha = self.git("rev-parse", "HEAD")
        (self.repo / "HANDOFF.md").write_text(
            self.handoff(final_sha)
        )
        self.cli(
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            "reconcile.md",
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "final checks passed; no workers active",
        )
        self.assertEqual(self.manifest()["state"], "closed")
        self.cli("init", "R2", "--base", "main")

    def test_close_accepts_reconciliation_pr_without_separate_report(self):
        self.start()
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "cancelled",
            "--evidence",
            "Worker stopped; remaining work tracked in backlog",
        )
        (self.repo / "backlog.md").write_text(
            "TASK-1 ready; missing fixture recorded.\n"
        )
        self.git("add", "backlog.md")
        self.git("commit", "-qm", "reconcile task status in existing project state")
        final_sha = self.git("rev-parse", "HEAD")
        (self.repo / "HANDOFF.md").write_text(self.handoff(final_sha))
        reference = "https://example.invalid/project/pull/2"
        self.cli(
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            reference,
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "Final checks passed",
        )
        self.assertEqual(self.manifest()["state"], "closed")
        self.assertEqual(self.manifest()["reconciliation"], reference)
        self.assertFalse((self.repo / "reconcile.md").exists())
        self.cli("init", "R2", "--base", "main")

    def test_close_rejects_malformed_reconciliation_url(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        (self.repo / "HANDOFF.md").write_text(self.handoff())
        for reference in (
            "https:///missing-host",
            "https://",
            "ftp://example.invalid/evidence",
        ):
            self.cli(
                "close",
                "R1",
                "--main",
                "main",
                "--reconciliation",
                reference,
                "--handoff",
                "HANDOFF.md",
                "--evidence",
                "checks",
                ok=False,
            )
        self.assertEqual(self.manifest()["state"], "open")

    def test_local_evidence_requires_committed_file_and_current_handoff(self):
        self.start()
        self.cli(
            "resolve", "R1", "A1", "--outcome", "cancelled", "--evidence", "Stopped"
        )
        (self.repo / "reconcile.md").write_text("Uncommitted evidence\n")
        (self.repo / "HANDOFF.md").write_text(self.handoff())
        args = (
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            "reconcile.md",
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "checks",
        )
        self.cli(*args, ok=False)
        self.git("add", "reconcile.md")
        self.git("commit", "-qm", "reconcile")
        self.cli(*args, ok=False)

    def test_merged_round_closes_and_terminal_result_cannot_change(self):
        self.start()
        result = self.submit()
        self.cli("record", "R1", "--result", str(result))
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "merged",
            "--head",
            self.base,
            "--merge",
            self.base,
            "--evidence",
            "Independent review and actual merge verified",
        )
        self.cli("record", "R1", "--result", str(result), ok=False)
        (self.repo / "HANDOFF.md").write_text(self.handoff())
        self.cli(
            "close",
            "R1",
            "--main",
            "main",
            "--reconciliation",
            "README.md",
            "--handoff",
            "HANDOFF.md",
            "--evidence",
            "final check passed",
        )
        self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "cancelled",
            "--evidence",
            "late edit",
            ok=False,
        )

    def test_runtime_records_must_be_ignored(self):
        (self.repo / ".gitignore").write_text("HANDOFF.md\n")
        self.spec.unlink()
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "remove runtime ignore")
        rejected = self.cli("init", "R1", "--base", "main", ok=False)
        self.assertIn(".gitignore", rejected.stderr)
        self.assertFalse((self.repo / ".agent-runs/R1").exists())

    def test_git_failure_reports_git_reason(self):
        rejected = self.cli("init", "R1", "--base", "no-such-ref", ok=False)
        self.assertIn("fatal:", rejected.stderr)

    def test_unreadable_round_record_names_the_file(self):
        self.start()
        (self.repo / ".agent-runs/R1/round.json").write_text("")
        rejected = self.cli("init", "R2", "--base", "main", ok=False)
        self.assertIn("round.json", rejected.stderr)

    def test_merged_resolution_requires_the_reviewed_head(self):
        self.start()
        self.cli("record", "R1", "--result", str(self.submit()))
        rejected = self.cli(
            "resolve",
            "R1",
            "A1",
            "--outcome",
            "merged",
            "--merge",
            self.base,
            "--evidence",
            "reviewed",
            ok=False,
        )
        self.assertIn("--head", rejected.stderr)

    def goal(self, rows=None):
        """A repo with a [goal]: owner id "me", status rows in an ignored file."""
        (self.repo / ".agent").mkdir(exist_ok=True)
        (self.repo / ".agent/config.toml").write_text(
            '[goal]\nrepo = "me"\nstatus = ".agent-runs/status.json"\n'
        )
        self.git("add", ".agent/config.toml")
        self.git("commit", "-qm", "goal")
        self.base = self.git("rev-parse", "HEAD")
        rows = rows or {
            "r1": {"state": "red", "owner": "me"},
            "r2": {"state": "green", "owner": "me"},
            "r3": {"state": "red", "owner": "other"},
        }
        (self.repo / ".agent-runs/status.json").write_text(json.dumps({"rows": rows}))
        self.cli("init", "R1", "--base", "main")

    def assign(self, name, *extra, ok=True):
        return self.cli(
            "assign", "R1", name, "--item", f"TASK-{name}", "--branch", f"task/{name}",
            "--spec", str(self.spec), *extra, ok=ok,
        )  # fmt: skip

    def record(self, name, *extra, ok=True):
        packet = self.manifest()["assignments"][name]["packet_sha256"]
        result = self.submit(assignment=name, packet_sha256=packet)
        return self.cli("record", "R1", "--result", str(result), *extra, ok=ok)

    def test_goal_repo_assigns_only_its_red_rows_or_repairs(self):
        self.goal()
        refused = self.assign("A1", ok=False)
        self.assertIn("goal wait", refused.stderr)
        for row, why in (("r2", "not red"), ("r3", "owned by other"), ("r9", "not in")):
            self.assertIn(why, self.assign("A1", "--row", row, ok=False).stderr)
        self.assign("A1", "--row", "r1")
        self.assertEqual(self.manifest()["assignments"]["A1"]["row"], "r1")
        self.assign("A2", "--repair", "ZZ", ok=False)
        self.assign("A2", "--row", "r1", "--repair", "A1", ok=False)
        self.assign("A2", "--repair", "A1")
        repair = self.manifest()["assignments"]["A2"]
        self.assertEqual((repair["repair"], repair["row"]), ("A1", "r1"))

    def test_goal_rows_may_come_from_a_status_command(self):
        (self.repo / ".agent").mkdir()
        rows = json.dumps([{"id": "r1", "state": "red", "owner": "me"}])
        command = json.dumps([sys.executable, "-c", f"print({rows!r})"])
        (self.repo / ".agent/config.toml").write_text(f'[goal]\nrepo = "me"\ncommand = {command}\n')
        self.git("add", ".agent/config.toml")
        self.git("commit", "-qm", "goal")
        self.cli("init", "R1", "--base", "main")
        self.assign("A1", "--row", "r1")

    def test_without_a_goal_assign_is_unchanged_and_row_is_refused(self):
        self.start()
        self.assertIn("[goal]", self.assign("A2", "--row", "r1", ok=False).stderr)
        for _ in range(4):  # no fix cap either
            self.record("A1")

    def test_goal_fix_cap_refuses_a_third_repair_without_a_ruling(self):
        self.goal()
        self.assign("A1", "--row", "r1")
        for _ in range(3):  # the first result, then two repairs
            self.record("A1")
        refused = self.record("A1", ok=False)
        self.assertIn("two repair results", refused.stderr)
        self.assertEqual(len(self.manifest()["assignments"]["A1"]["results"]), 3)
        self.record("A1", "--ruling", "decisions/0058")
        self.assertEqual(self.manifest()["assignments"]["A1"]["repair_rulings"], ["decisions/0058"])

    def test_goal_fix_cap_counts_results_of_repair_assignments(self):
        self.goal()
        self.assign("A1", "--row", "r1")
        self.record("A1")
        self.assign("A2", "--repair", "A1")
        self.record("A2")
        self.record("A1")
        self.assign("A3", "--repair", "A1")
        self.assertIn("two repair results", self.record("A3", ok=False).stderr)

    def test_goal_repair_of_a_repair_counts_against_the_original(self):
        self.goal()
        self.assign("A1", "--row", "r1")
        self.record("A1")
        self.assign("A2", "--repair", "A1")
        self.record("A2")
        self.assign("A3", "--repair", "A2")
        self.assertEqual(self.manifest()["assignments"]["A3"]["repair"], "A1")
        self.record("A3")
        self.assertIn("A1 has had two repair results", self.record("A3", ok=False).stderr)

    def test_unsafe_round_id_and_dirty_base_are_rejected(self):
        self.cli("init", "../outside", "--base", "main", ok=False)
        (self.repo / "README.md").write_text("dirty\n")
        self.cli("init", "R1", "--base", "main", ok=False)


if __name__ == "__main__":
    unittest.main()

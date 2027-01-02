"""The role/model table: no launch on an unnamed or unlisted model, and use is checked after."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("loop_models", ROOT / "scripts" / "loop_models.py")
lm = importlib.util.module_from_spec(_spec)
sys.modules["loop_models"] = lm
_spec.loader.exec_module(lm)

CONFIG = {
    "supervisor": {
        "models": {
            "claude": {
                "planner": "claude-opus-5-5",
                "increment": ["claude-opus-5-5", "claude-sonnet-5-5"],
                "watch": ["claude-haiku-5-5", "claude-sonnet-5-5"],
                "consult": "claude-fable-5-2",
            },
            "codex": {"planner": "gpt-a", "increment": "gpt-a"},
        }
    }
}
TABLE = lm.parse_table(CONFIG)


class ResolveTests(unittest.TestCase):
    def test_the_first_model_of_a_role_is_its_default(self):
        self.assertEqual(lm.resolve(TABLE, "claude", "planner"), "claude-opus-5-5")
        self.assertEqual(lm.resolve(TABLE, "claude", "watch"), "claude-haiku-5-5")

    def test_a_claude_alias_becomes_the_listed_id(self):
        self.assertEqual(lm.resolve(TABLE, "claude", "increment", "sonnet"), "claude-sonnet-5-5")

    def test_a_model_outside_the_role_is_refused(self):
        for role, wanted in (
            ("increment", "fable"),
            ("planner", "claude-fable-5-2"),
            ("planner", "sonnet"),
        ):
            with self.subTest(role=role, wanted=wanted), self.assertRaises(lm.ModelError):
                lm.resolve(TABLE, "claude", role, wanted)

    def test_a_harness_or_role_without_an_entry_is_refused(self):
        for harness, role in (("agy", "planner"), ("codex", "watch")):
            with self.subTest(harness=harness), self.assertRaises(lm.ModelError):
                lm.resolve(TABLE, harness, role, "some-model")

    def test_without_a_table_a_model_must_still_be_named(self):
        self.assertEqual(lm.resolve({}, "claude", "planner", "opus"), "opus")
        with self.assertRaisesRegex(lm.ModelError, "name"):
            lm.resolve({}, "claude", "planner")

    def test_a_bad_table_is_refused(self):
        bad = (
            {"claude": {"planner": "opus"}},  # an alias moves; the table names ids
            {"claude": {"planner": ""}},
            {"claude": {"planer": "claude-opus-5-5"}},
            {"clod": {"planner": "claude-opus-5-5"}},
            {"claude": {"increment": "claude-fable-5-2", "consult": "claude-fable-5-2"}},
        )
        for models in bad:
            with self.subTest(models=models), self.assertRaises(lm.ModelError):
                lm.parse_table({"supervisor": {"models": models}})

    def test_a_supervisor_section_or_models_entry_that_is_not_a_table_is_refused(self):
        for config in (
            {"supervisor": "claude"},
            {"supervisor": {"models": "claude-opus-5-5"}},
            {"supervisor": {"models": ["claude-opus-5-5"]}},
        ):
            with self.subTest(config=config), self.assertRaises(lm.ModelError):
                lm.parse_table(config)
        self.assertEqual(lm.parse_table({"supervisor": {}}), {})

    def test_an_unreadable_config_is_refused_not_read_as_no_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(lm.load_table(Path(tmp)), {})
            (Path(tmp) / ".agent").mkdir()
            (Path(tmp) / ".agent/config.toml").write_text("[supervisor\n")
            with self.assertRaises(lm.ModelError):
                lm.load_table(Path(tmp))


class ModelFileTests(unittest.TestCase):
    profile = """[supervisor]
planner = "codex"
planner_effort = "medium"
lane_harnesses = ["codex"]
[supervisor.models.codex]
planner = "gpt-plan"
increment = "gpt-build"
review = "gpt-review"
watch = "gpt-watch"
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        agent = self.root / ".agent"
        agent.mkdir()
        (agent / "config.toml").write_text(
            '[supervisor]\nplanner = "agy"\nplanner_model = "old"\nlane_harnesses = ["agy"]\n'
            '[supervisor.models.agy]\nplanner = "old"\nincrement = "old"\nconsult = "special"\n'
        )
        self.path = agent / "models.toml"
        self.path.write_text(self.profile)

    def test_codex_only_replaces_old_harnesses_for_lanes_and_review(self):
        table = lm.load_table(self.root)
        self.assertEqual(list(table), ["codex"])
        self.assertEqual(lm.resolve(table, "codex", "increment"), "gpt-build")
        self.assertEqual(lm.reviewer(table, "codex"), ("codex", "gpt-review"))
        with self.assertRaises(lm.ModelError):
            lm.resolve(table, "agy", "increment")

    def test_manager_inherits_planner_unless_given_its_own_model(self):
        with mock.patch.object(lm, "ROOT", self.root), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lm.main(["manager"]), 0)
            self.assertEqual(out.getvalue().strip(), "codex gpt-plan")
            self.path.write_text(self.profile + 'manager = "gpt-manage"\n')
            with mock.patch.object(lm.os, "execvp", side_effect=SystemExit) as launch:
                with self.assertRaises(SystemExit):
                    lm.main(["manager", "--launch"])
                launch.assert_called_once_with("codex", ["codex", "-m", "gpt-manage"])
        self.assertNotIn("gpt-manage", lm.loop_models(lm.load_table(self.root), "codex"))

    def test_invalid_or_out_of_scope_settings_refuse_instead_of_falling_back(self):
        for text in (
            "", "[broken", self.profile + '[merge_guard]\nallow_pending = true',
            self.profile + '[supervisor.harness_commands]\ncodex = "other"',
            self.profile.replace("[supervisor]", '[supervisor]\npermission_mode = "other"'),
            self.profile + 'consult = "new"', self.profile + 'manager = "special"',
            self.profile.replace("gpt-build", "claude-fable-5-2"),
            self.profile.replace("gpt-build", "gemini-4-carbon-high"),
            self.profile.replace("gpt-build", "x; echo unsafe"),
            self.profile.replace('["codex"]', '["agy"]'),
            self.profile.replace('planner = "codex"', 'planner = "agy"'),
            self.profile.replace("codex", "opencode"),
            self.profile.replace("[supervisor]", '[supervisor]\nmanager = "opencode"')
            + '[supervisor.models.opencode]\nmanager = "vendor/manager"\n',
        ):
            with self.subTest(text=text), self.assertRaisesRegex(lm.ModelError, "models.toml"):
                self.path.write_text(text)
                lm.load_table(self.root)

    def test_manager_can_use_a_separate_harness_without_becoming_a_reviewer(self):
        self.path.write_text(
            self.profile.replace("[supervisor]", '[supervisor]\nmanager = "agy"')
            + '[supervisor.models.agy]\nmanager = "gem-manage"\n'
        )
        config = lm.load_config(self.root)
        table = lm.parse_table(config)
        self.assertEqual(lm.manager_default(config, table), ("agy", "gem-manage"))
        self.assertEqual(table["agy"]["consult"], ["special"])
        self.assertEqual(lm.reviewer(table, "codex"), ("codex", "gpt-review"))

    def test_manager_only_claude_still_pins_the_manager_and_denies_routine_consult_use(self):
        table = {"claude": {"manager": ["claude-manager"], "consult": ["claude-fable-5-2"]}}
        flags = lm.launch_args(table, "claude", "claude-manager", "manager")
        self.assertIn("--settings", flags)
        settings = json.loads(flags[flags.index("--settings") + 1])
        self.assertIn("Agent(model:fable)", settings["permissions"]["deny"])
        self.assertIn("claude-manager", settings["availableModels"])

    def test_existing_and_separate_tables_launch_each_harness_the_same_way(self):
        cases = {
            "claude": ("claude-opus-5-5", "--model", ["-p"]),
            "agy": ("gemini-4-neon-high", "--model", ["-p"]),
            "codex": ("gpt-plan", "-m", ["exec"]),
        }
        for harness, (model, flag, args) in cases.items():
            with self.subTest(harness=harness):
                settings = (
                    f'[supervisor]\nplanner = "{harness}"\nlane_harnesses = ["{harness}"]\n'
                    f'[supervisor.models.{harness}]\nplanner = "{model}"\n'
                    f'increment = ["{model}", "{model}-alt"]\nwatch = "{model}"\n'
                )
                self.path.unlink(missing_ok=True)
                self.path.with_name("config.toml").write_text(settings)
                legacy = lm.load_table(self.root)
                self.path.write_text(settings)
                active = lm.load_table(self.root)
                self.assertEqual(active, legacy)
                self.assertEqual(lm.manager_default(lm.load_config(self.root), active), (harness, model))
                self.assertEqual(lm.launch_args(active, harness, model, "manager")[:2], [flag, model])
                for role in ("increment", "watch", "review"):
                    cmd = lm.command(active, harness, role, "", args)
                    self.assertEqual(cmd, lm.command(legacy, harness, role, "", args))
                    self.assertEqual(cmd[cmd.index(flag) + 1], model)
                self.assertEqual(lm.reviewer(active, harness), (harness, model))

    def test_mixed_harness_order_and_independent_review_survive_a_manager_change(self):
        self.path.write_text(
            '[supervisor]\nplanner = "claude"\nmanager = "agy"\n'
            'lane_harnesses = ["agy", "opencode"]\n'
            '[supervisor.models.claude]\nplanner = "claude-opus-5-5"\n'
            '[supervisor.models.agy]\nmanager = "gem-manage"\nincrement = "gem-build"\nreview = "gem-review"\n'
            '[supervisor.models.opencode]\nincrement = "vendor/build#fast"\n'
        )
        config = lm.load_config(self.root)
        table = lm.parse_table(config)
        self.assertEqual(config["supervisor"]["lane_harnesses"], ["agy", "opencode"])
        self.assertEqual(lm.manager_default(config, table), ("agy", "gem-manage"))
        self.assertEqual(lm.reviewer(table, "agy"), ("opencode", "vendor/build#fast"))
        self.assertEqual(lm.command(table, "opencode", "increment", "", ["run", "--auto"]),
                         ["opencode", "run", "-m", "vendor/build#fast", "--auto"])
        self.assertEqual(lm.reviewer(table, "opencode"), ("agy", "gem-review"))
        self.assertIn("--settings", lm.command(table, "agy", "review", "", ["-p"]))


class LaunchTests(unittest.TestCase):
    def test_claude_sessions_cannot_reach_the_consult_model(self):
        args = lm.launch_args(TABLE, "claude", "claude-opus-5-5")
        self.assertEqual(args[:2], ["--model", "claude-opus-5-5"])
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(
            settings["availableModels"],
            ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
        )
        self.assertIn("Agent(fable-consult)", settings["permissions"]["deny"])

    def test_a_planner_reaches_the_consult_model_only_through_its_agent(self):
        args = lm.launch_args(TABLE, "claude", "claude-opus-5-5", "planner")
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertIn(
            "claude-fable-5-2", settings["availableModels"]
        )  # or the agent would fall back
        self.assertEqual(
            settings["permissions"]["deny"],
            ["Agent(model:fable)", "Agent(model:claude-fable-5-2*)"],
        )

    def test_run_places_the_model_after_a_subcommand(self):
        argv = lm.command(TABLE, "codex", "increment", "", ["exec", "-C", "w", "task"])
        self.assertEqual(argv, ["codex", "exec", "-m", "gpt-a", "-C", "w", "task"])
        argv = lm.command(TABLE, "claude", "increment", "sonnet", ["-p", "task"])
        self.assertEqual(argv[:3], ["claude", "--model", "claude-sonnet-5-5"])
        self.assertEqual(argv[-2:], ["-p", "task"])

    def test_run_refuses_a_second_model_or_settings_flag(self):
        for extra in (["--model", "fable"], ["--model=fable"], ["--settings", "{}"]):
            with self.subTest(extra=extra), self.assertRaises(lm.ModelError):
                lm.command(TABLE, "claude", "increment", "", [*extra, "-p", "x"])
        with self.assertRaises(lm.ModelError):
            lm.command(TABLE, "codex", "increment", "", ["exec", "-m", "other", "x"])

    def test_run_refuses_other_ways_to_name_a_model(self):
        for harness, args in (
            ("codex", ["exec", "-mgpt-b", "x"]),
            ("codex", ["exec", "-c", "model=gpt-b", "x"]),
            ("codex", ["exec", "--profile", "other", "x"]),
            ("codex", ["exec", "-pother", "x"]),
            ("codex", ["exec", "-c", "profile=other", "x"]),
            ("codex", ["exec", "-c", 'model = "gpt-b"', "x"]),
            ("codex", ["exec", "-cmodel=gpt-b", "x"]),
            ("codex", ["exec", "-c=model=gpt-b", "x"]),
            ("codex", ["exec", "--config=model=gpt-b", "x"]),
            ("claude", ["-p", "--fallback-model", "fable", "x"]),
        ):
            with self.subTest(args=args), self.assertRaises(lm.ModelError):
                lm.command(TABLE, harness, "increment", "", args)
        kept = ["exec", "-c", "model_reasoning_effort=high", "x"]
        self.assertEqual(lm.command(TABLE, "codex", "increment", "", kept)[-3:], kept[1:])

    def test_run_works_without_any_flags(self):
        self.assertEqual(lm.command(TABLE, "codex", "increment", "", [])[0], "codex")

    def test_run_leaves_the_task_text_alone(self):
        argv = lm.command(TABLE, "claude", "increment", "", ["-p", "--", "explain --model fable"])
        self.assertEqual(argv[-1], "explain --model fable")


class ReviewerTests(unittest.TestCase):
    def test_review_goes_to_another_harness_when_the_table_has_one(self):
        self.assertEqual(lm.reviewer(TABLE, "claude"), ("codex", "gpt-a"))  # increment stands in
        self.assertEqual(lm.reviewer(TABLE, "codex"), ("claude", "claude-opus-5-5"))
        table = lm.parse_table({"supervisor": {"models": {
            "claude": {"increment": "claude-opus-5-5"},
            "codex": {"increment": "gpt-a"},
            "agy": {"increment": "gem-b", "review": ["gem-r"]},
        }}})  # fmt: skip
        self.assertEqual(lm.reviewer(table, "claude"), ("agy", "gem-r"))  # a named reviewer first
        self.assertEqual(lm.resolve(table, "agy", "review"), "gem-r")
        self.assertEqual(lm.resolve(table, "codex", "review"), "gpt-a")

    def test_one_harness_reviews_its_own_work_and_no_table_names_nothing(self):
        alone = lm.parse_table({"supervisor": {"models": {"claude": CONFIG["supervisor"]["models"]["claude"]}}})
        self.assertEqual(lm.reviewer(alone, "claude"), ("claude", "claude-opus-5-5"))
        self.assertEqual(lm.reviewer({}, "codex"), ("codex", ""))

    def test_the_round_prompt_and_the_cli_name_the_cross_harness_reviewer(self):
        self.assertTrue(any("review" in line and "another harness" in line for line in lm.prompt_rules(TABLE)))
        alone = lm.parse_table({"supervisor": {"models": {"codex": {"increment": "gpt-a"}}}})
        self.assertFalse(any("another harness" in line for line in lm.prompt_rules(alone)))
        out = io.StringIO()
        with mock.patch.object(lm, "load_table", return_value=TABLE), redirect_stdout(out):
            self.assertEqual(lm.main(["reviewer", "claude"]), 0)
        self.assertEqual(out.getvalue().split(), ["codex", "gpt-a"])


AGY = lm.parse_table({"supervisor": {"models": {
    "claude": {"increment": "claude-opus-5-5"},
    "agy": {"increment": "gem-b", "review": ["gem-r"]},
}}})  # fmt: skip


class ReviewLaunchTests(unittest.TestCase):
    """A Claude planner's auto mode refuses to start agy with every permission skipped."""

    def test_an_agy_review_gets_an_allow_list_instead_of_skipped_permissions(self):
        argv = lm.command(AGY, "agy", "review", "", ["-p", "review PR 7"], allow=["scripts/gate.sh"])
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
        self.assertEqual(argv[argv.index("--model") + 1], "gem-r")
        rules = json.loads(argv[argv.index("--settings") + 1])["permissions"]
        for wanted in ("command(git)", "command(gq)", "command(cargo)", "command(scripts/gate.sh)"):
            self.assertIn(wanted, rules["allow"])
        for wanted in ("command(gh pr merge)", "command(git push)", "command(gh pr create)", "command(gh run)", "command(git -C)"):
            self.assertIn(wanted, rules["deny"])
        self.assertFalse(any(r.endswith("*)") for r in rules["allow"] + rules["deny"]))  # never matches
        self.assertIn("command(env)", rules["allow"])  # a review reads its environment; leaving it out ends the run
        self.assertEqual(argv[-2:], ["-p", "review PR 7"])

    def test_a_permission_flag_on_an_agy_review_is_refused(self):
        for flag in ("--dangerously-skip-permissions", "--mode=auto", "--sandbox"):
            with self.subTest(flag), self.assertRaises(lm.ModelError):
                lm.command(AGY, "agy", "review", "", ["-p", flag, "task"])

    def test_agy_work_lanes_and_other_reviewers_are_unchanged(self):
        argv = lm.command(AGY, "agy", "increment", "", ["-p", "--dangerously-skip-permissions", "t"])
        self.assertNotIn("--settings", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("accept-edits", lm.command(AGY, "claude", "review", "", ["-p", "t"]))

    def test_projects_add_review_commands_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(lm.review_allow(root), [])
            (root / ".agent").mkdir()
            (root / ".agent/config.toml").write_text('[supervisor]\nreview_allow = ["make gate"]\n')
            self.assertEqual(lm.review_allow(root), ["make gate"])
            (root / ".agent/config.toml").write_text('[supervisor]\nreview_allow = "make gate"\n')
            self.assertEqual(lm.review_allow(root), ["make gate"])  # one string, not its letters

    def test_the_round_prompt_says_how_to_start_a_review_and_to_report_a_fallback(self):
        text = "\n".join(lm.prompt_rules(AGY))
        self.assertIn("--role review --", text)
        self.assertIn("agy: -p and no permission flag", text)
        self.assertIn("Codex: exec", text)  # codex reads -p as --profile
        self.assertIn("review fell back", text)


class UnattendedTests(unittest.TestCase):
    def test_every_harness_has_flags_that_never_wait_on_a_dialog(self):
        self.assertEqual(set(lm.UNATTENDED), set(lm.HARNESSES))
        self.assertEqual(lm.unattended_args("claude"), ["--permission-mode", "auto"])
        self.assertEqual(lm.unattended_args("claude", "dontAsk"), ["--permission-mode", "dontAsk"])
        self.assertEqual(lm.unattended_args("agy", "dontAsk"), lm.UNATTENDED["agy"])  # Claude's only

    def test_the_mode_is_read_from_the_projects_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(lm.permission_mode(root), "auto")  # no config
            (root / ".agent").mkdir()
            (root / ".agent/config.toml").write_text('[supervisor]\npermission_mode = "dontAsk"\n')
            self.assertEqual(lm.permission_mode(root), "dontAsk")
            (root / ".agent/config.toml").write_text("not toml [")
            self.assertEqual(lm.permission_mode(root), "auto")


class RoundUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.root = Path(tmp.name), Path(tmp.name) / "repo"
        patcher = mock.patch.object(lm.Path, "home", lambda: self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def write(path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_a_claude_round_counts_each_reply_once_with_its_subagents(self):
        def reply(rid, model, out):
            usage = {"input_tokens": 1, "cache_creation_input_tokens": 10,
                     "cache_read_input_tokens": 100, "output_tokens": out}  # fmt: skip
            return {"type": "assistant", "timestamp": "2026-12-27T08:00:00Z",
                    "message": {"id": rid, "model": model, "usage": usage}}  # fmt: skip

        own = lm.claude_logs(self.root)
        self.write(own / "s1.jsonl", [reply("r1", "opus", 5), reply("r1", "opus", 7), reply("r2", "opus", 3)])
        self.write(own / "s1/subagents/a.jsonl", [reply("r3", "haiku", 1)])
        self.write(own / "other.jsonl", [reply("r9", "opus", 1000)])  # the operator's own session
        use = lm.round_usage("claude", self.root, "s1", 0.0)
        self.assertEqual(use["model"], "opus")
        self.assertEqual(use["tokens"], 3 * 111 + 7 + 3 + 1)  # r1 once, at its final count
        self.assertIn("cache read 300", use["detail"])

    def test_a_codex_round_reads_the_planners_own_session_by_working_directory(self):
        def session(cwd, total):
            return [
                {"timestamp": "2026-12-27T08:00:00Z", "type": "session_meta", "payload": {"cwd": cwd}},
                {"timestamp": "2026-12-27T08:00:01Z", "type": "turn_context",
                 "payload": {"cwd": cwd, "model": "gpt-x"}},
                {"timestamp": "2026-12-27T08:00:02Z", "type": "event_msg", "payload": {
                    "type": "token_count", "info": {"total_token_usage": {"total_tokens": total}}}},
            ]  # fmt: skip

        sessions = self.home / ".codex/sessions/2026/12/27"
        self.write(sessions / "planner.jsonl", session(str(self.root), 1234))
        self.write(sessions / "lane.jsonl", session(str(self.root) + "-a1", 99))
        use = lm.round_usage("codex", self.root, "", 0.0)
        self.assertEqual((use["model"], use["tokens"]), ("gpt-x", 1234))

    def test_a_harness_without_a_readable_count_reports_none(self):
        self.assertIsNone(lm.round_usage("agy", self.root, "s", 0.0)["tokens"])


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patcher = mock.patch.object(lm.Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def claude(self, cwd, name, *rows):
        path = lm.claude_logs(Path(cwd)) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                json.dumps({"type": "assistant", "timestamp": at, "message": {"id": i, "model": m}})
                + "\n"
                for at, i, m in rows
            )
        )

    def test_unlisted_models_are_counted_once_per_reply_since_the_start(self):
        late, early = "2030-01-01T10:00:00.000Z", "2030-01-01T08:00:00.000Z"
        since = 1893488400.0  # 2030-01-01T09:00:00Z
        self.claude(
            "/w/lane_1", "a.jsonl",
            (early, "m0", "claude-fable-5-2"),
            (late, "m1", "claude-fable-5-2"), (late, "m1", "claude-fable-5-2"),
            (late, "m2", "claude-opus-5-5"), (late, "m3", "<synthetic>"),
            (late, "m4", "claude-haiku-5-5-20300101"),
        )  # fmt: skip
        with mock.patch.object(lm, "_recent", return_value=True):
            found = lm.audit(TABLE, since, lanes=[Path("/w/lane_1")])
        self.assertEqual(found, [("claude-fable-5-2", "lane_1", 1)])

    def test_only_the_planners_own_session_is_read_in_the_main_checkout(self):
        late = "2030-01-01T10:00:00.000Z"
        self.claude("/w/main", "manager.jsonl", (late, "m1", "claude-fable-5-2"))
        self.claude("/w/main", "plan.jsonl", (late, "m2", "claude-opus-5-5"))
        self.claude("/w/main", "plan/subagents/agent-1.jsonl", (late, "m3", "claude-fable-5-2"))
        with mock.patch.object(lm, "_recent", return_value=True):
            found = lm.audit(TABLE, 0.0, root=Path("/w/main"), session="plan")
        self.assertEqual(found, [("claude-fable-5-2", "planner subagent", 1)])

    def test_the_planners_own_transcript_and_its_subagents_are_reported_apart(self):
        late = "2030-01-01T10:00:00.000Z"
        self.claude("/w/main", "plan.jsonl", (late, "m1", "claude-fable-5-2"))
        self.claude("/w/main", "plan/subagents/agent-1.jsonl", (late, "m2", "claude-fable-5-2"))
        with mock.patch.object(lm, "_recent", return_value=True):
            found = lm.audit(TABLE, 0.0, root=Path("/w/main"), session="plan")
        self.assertCountEqual(
            found,
            [("claude-fable-5-2", "planner", 1), ("claude-fable-5-2", "planner subagent", 1)],
        )

    def test_a_planners_consult_agent_is_deliberate_a_lanes_is_not(self):
        late = "2030-01-01T10:00:00.000Z"
        for cwd, session in (("/w/main", "plan"), ("/w/lane", "x")):
            self.claude(cwd, f"{session}/subagents/agent-1.jsonl", (late, "m1", "claude-fable-5-2"))
            meta = lm.claude_logs(Path(cwd)) / session / "subagents/agent-1.meta.json"
            meta.write_text(json.dumps({"agentType": "fable-consult"}))
        with mock.patch.object(lm, "_recent", return_value=True):
            found = lm.audit(
                TABLE, 0.0, root=Path("/w/main"), session="plan", lanes=[Path("/w/lane")]
            )
        self.assertEqual(found, [("claude-fable-5-2", "lane", 1)])

    def test_codex_turns_are_read_by_working_directory(self):
        path = self.home / ".codex/sessions/2030/01/01/rollout.jsonl"
        path.parent.mkdir(parents=True)
        rows = [("/w/lane", "gpt-b"), ("/w/lane", "gpt-a"), ("/elsewhere", "gpt-b")]
        path.write_text(
            "".join(
                json.dumps({"type": "turn_context", "timestamp": "2030-01-01T10:00:00Z",
                            "payload": {"cwd": c, "model": m}}) + "\n"
                for c, m in rows
            )
        )  # fmt: skip
        with mock.patch.object(lm, "_recent", return_value=True):
            found = lm.audit(TABLE, 0.0, lanes=[Path("/w/lane")])
        self.assertEqual(found, [("gpt-b", "lane", 1)])


class LaneMemoryTests(unittest.TestCase):
    def test_a_lane_removed_before_the_audit_is_still_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "audit.json"
            state.write_text(json.dumps({"at": 5.0}))
            with mock.patch.object(lm, "lane_paths", return_value=[Path("/w/a"), Path("/w/b")]):
                lm.track_lanes(state, Path("/w"))
            with mock.patch.object(lm, "lane_paths", return_value=[Path("/w/b"), Path("/w/c")]):
                seen = lm.seen_lanes(state, Path("/w"))
            self.assertEqual(seen, [Path("/w/a"), Path("/w/b"), Path("/w/c")])
            self.assertEqual(json.loads(state.read_text())["at"], 5.0)

    def test_a_damaged_note_or_an_unreadable_path_never_stops_the_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "audit.json"
            state.write_text(json.dumps({"lanes": [1, None, "/w/a"]}))
            with mock.patch.object(lm, "lane_paths", return_value=[Path("/w/b")]):
                lm.track_lanes(state, Path("/w"))
            self.assertEqual(json.loads(state.read_text())["lanes"], ["/w/a", "/w/b"])
            bad = UnicodeDecodeError("utf-8", b"\xe4", 0, 1, "bad")
            with mock.patch.object(lm, "lane_paths", side_effect=bad):
                lm.track_lanes(state, Path("/w"))

    def test_tracking_never_stops_the_loop(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                lm, "lane_paths", side_effect=lm.subprocess.TimeoutExpired("git", 60)
            ),
        ):
            lm.track_lanes(Path(tmp) / "audit.json", Path("/w"))

    def test_the_main_checkout_is_never_a_lane_even_from_a_linked_worktree(self):
        out = "worktree /w/main\nHEAD a\n\nworktree /w/sup\nHEAD a\n\nworktree /w/lane\nHEAD a\n"
        with mock.patch.object(lm.subprocess, "run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(lm.lane_paths(Path("/w/sup")), [Path("/w/lane")])


class RunCliTests(unittest.TestCase):
    def run_cli(self, *argv):
        with (
            mock.patch.object(lm, "load_table", lambda *_a: TABLE),
            mock.patch.object(lm.os, "execvp", side_effect=SystemExit) as execvp,
            self.assertRaises(SystemExit),
        ):
            lm.main(["run", *argv])
        return execvp.call_args.args[1]

    def test_the_documented_form_reads_the_role_and_passes_the_rest_on(self):
        line = self.run_cli("claude", "--role", "watch", "--", "-p", "--", "do --model x")
        self.assertEqual(line[:3], ["claude", "--model", TABLE["claude"]["watch"][0]])
        self.assertEqual(line[-3:], ["-p", "--", "do --model x"])
        self.assertNotIn("--role", line)

    def test_cli_arguments_without_the_separator_are_an_error_not_passed_on(self):
        with (
            mock.patch.object(lm.os, "execvp") as execvp,
            mock.patch("sys.stderr"),
            self.assertRaises(SystemExit),
        ):
            lm.main(["run", "claude", "-p", "task"])
        execvp.assert_not_called()


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = {"supervisor": {"planner": "agy", "lane_harnesses": ["agy", "codex", "claude"],
                                     "models": dict.fromkeys(lm.INTERACTIVE, "default")}}
        self.table = lm.parse_table(self.config)
        patch = mock.patch.object(lm.shutil, "which", side_effect=lambda h: h)
        patch.start()
        self.addCleanup(patch.stop)

    def test_role_defaults_are_opt_in(self):
        for h, planner, worker, watch in [
            ("agy", "gemini-4-neon-medium", "gemini-4-neon-medium", "gemini-helium-low"),
            ("codex", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-sol"),
            ("claude", "claude-opus-5-5", "claude-opus-5-5", "claude-haiku-5-5"),
        ]:
            self.assertEqual(lm.resolve(self.table, h, "planner"), planner)
            self.assertEqual(lm.resolve(self.table, h, "increment"), worker)
            self.assertEqual(lm.resolve(self.table, h, "watch"), watch)
            self.assertEqual(lm.manager_default({"supervisor": {"manager": h}}, self.table), (h, planner))
        for role in ("manager", "watch"):
            argv = lm.launch_args(self.table, "codex", lm.resolve(self.table, "codex", role), role)
            self.assertIn('model_reasoning_effort="low"', argv)
        self.assertNotIn("agy", TABLE)
        with self.assertRaises(lm.ModelError):
            lm.parse_table({"supervisor": {"models": {"opencode": "default"}}})

    def test_sol_effort_follows_role_in_pinned_commands(self):
        for role, effort in (("increment", "high"), ("watch", "low")):
            cmd = lm.command(self.table, "codex", role, "", ["exec", "task"])
            self.assertEqual(cmd, ["codex", "exec", "-m", "gpt-6.2-sol", "-c",
                                   f'model_reasoning_effort="{effort}"', "task"])
        self.assertEqual(lm.launch_args({}, "codex", "gpt-6.1-terra", "increment"),
                         ["-m", "gpt-6.1-terra"])
        self.assertIn('model_reasoning_effort="low"',
                      lm.launch_args({}, "codex", "gpt-6.1-terra", "watch"))

    def test_watch_failover_keeps_low_effort(self):
        result = lm.subprocess.CompletedProcess
        limit = result([], 1, "", "You've hit your usage limit.")
        _, _, calls = self.dispatch([limit, limit, result([], 0, "ok", "")], "watch")
        self.assertIn("gemini-helium-low", calls[0])
        self.assertIn("gpt-6.2-sol", calls[1])
        self.assertIn('model_reasoning_effort="low"', calls[1])
        self.assertIn("claude-haiku-5-5", calls[2])

    def test_consultation_is_high_effort_only_on_the_named_agent(self):
        rules = "\n".join(lm.prompt_rules(TABLE))
        self.assertIn('subagent_type="fable-consult", effort="high"', rules)
        self.assertIn("Opus", rules)
        self.assertNotIn("fable-consult", "\n".join(lm.prompt_rules(self.table)))
        for role in (*lm.ROLES, "manager"):
            with self.assertRaises(lm.ModelError):
                lm.resolve(TABLE, "claude", role, "claude-fable-5-2")

    def test_carbon_high_is_for_authorized_keystone_consultations_only(self):
        self.assertNotIn("carbon-high", " ".join(lm.prompt_rules(self.table)))
        self.config["supervisor"]["models"]["agy"] = {
            "planner": "gemini-4-neon-medium", "consult": "gemini-4-carbon-high",
        }
        table = lm.parse_table(self.config)
        rules = " ".join(lm.prompt_rules(table))
        self.assertIn("agy --model gemini-4-carbon-high --mode plan", rules)
        self.assertIn("keystone", rules)
        self.assertNotIn("fable-consult", rules)
        for role in (*lm.ROLES, "manager"):
            with self.assertRaises(lm.ModelError):
                lm.resolve(table, "agy", role, "gemini-4-carbon-high")
        _, _, calls = self.dispatch([lm.subprocess.CompletedProcess([], 0, "ok", "")],
                                    "advice", prefer="agy")
        self.assertIn("gemini-4-neon-medium", calls[0])
        self.assertNotIn("gemini-4-carbon-high", calls[0])

    def test_manager_uses_available_harness_only(self):
        self.assertEqual(lm.manager_default(self.config, self.table, {"agy"}), ("codex", "gpt-6.3-astra"))
        with self.assertRaises(lm.ModelError):
            lm.manager_default(self.config, self.table, set(lm.INTERACTIVE))

    def dispatch(self, results, role="increment", **kwargs):
        out = io.StringIO()
        with mock.patch.object(lm.subprocess, "run", side_effect=results) as run, redirect_stdout(out), mock.patch("sys.stderr"):
            rc = lm.dispatch(self.config, role, "the task", **kwargs)
        return rc, out.getvalue(), [call.args[0] for call in run.call_args_list]

    def test_dispatch_retries_only_quota_on_same_task(self):
        result = lm.subprocess.CompletedProcess
        rc, output, lines = self.dispatch([result([], 0, "Quota limit reached. Resets in 3h", ""),
                                         result([], 1, "", "ERROR: You've hit your usage limit."),
                                         result([], 0, "done", "")])
        self.assertEqual((rc, output), (0, "done"))
        self.assertEqual([line[0] for line in lines], ["agy", "codex", "claude"])
        self.assertIn("gpt-6.2-sol", lines[1])
        self.assertIn('model_reasoning_effort="high"', lines[1])
        self.assertTrue(all(line[-1].endswith("the task") for line in lines))
        self.assertNotIn("--dangerously-skip-permissions", lines[1])
        for rc, text in [(1, "build failed"), (0, "tests cover quota limit reached"),
                         (0, "You've reached your file size limit."), (0, "Quota limit reached tests passed")]:
            code, _, lines = self.dispatch([result([], rc, text, "")])
            self.assertEqual((code, len(lines)), (rc, 1))

    def test_dispatch_uses_other_authorized_roles_after_preferences(self):
        self.config["supervisor"]["lane_harnesses"] = ["agy"]
        result = lm.subprocess.CompletedProcess
        notice = "5-hour third-party usage limit reached. Switch to Gemini models. Resets in 57m"
        _, _, lines = self.dispatch([result([], 0, notice, ""), result([], 0, "ok", "")])
        self.assertEqual([line[0] for line in lines], ["agy", "codex"])
        _, _, lines = self.dispatch([result([], 0, "ok", "")], "watch", unavailable={"agy"})
        self.assertEqual(lines[0][0], "codex")

    def test_claude_weekly_limit(self):
        result = lm.subprocess.CompletedProcess
        notice = "You've hit your weekly limit · resets Dec 18, 2pm (UTC)"
        _, _, lines = self.dispatch([result([], 1, "", notice), result([], 0, "ok", "")],
                                    "advice", prefer="claude")
        self.assertEqual([line[0] for line in lines], ["claude", "codex"])

    def test_dispatch_skips_blocked_reviewers_and_cannot_use_consult_models(self):
        ok = lm.subprocess.CompletedProcess([], 0, "ok", "")
        _, _, lines = self.dispatch([ok], "review", builder="claude", unavailable={"codex"})
        self.assertEqual(lines[0][0], "agy")
        self.assertIn("--settings", lines[0])
        self.assertNotIn("--dangerously-skip-permissions", lines[0])
        _, _, lines = self.dispatch([ok], "advice", unavailable={"agy"})
        self.assertIn('model_reasoning_effort="high"', lines[0])
        self.assertIn("gpt-6.3-astra", lines[0])
        with self.assertRaises(lm.ModelError):
            self.dispatch([], unavailable=set(lm.INTERACTIVE))

    def test_advice_is_bounded_and_pinned_on_each_harness(self):
        for h in lm.INTERACTIVE:
            _, _, lines = self.dispatch([lm.subprocess.CompletedProcess([], 0, "ok", "")],
                                        "advice", prefer=h)
            self.assertEqual(lines[0][0], h)
            self.assertIn(lm.resolve(self.table, h, "planner"), lines[0])
            self.assertNotIn("--dangerously-skip-permissions", lines[0])
            if h != "codex":
                self.assertIn("high", lines[0])

    def test_profile_expands_only_named_harnesses_and_keeps_consult_protected(self):
        self.config["supervisor"]["models"].pop("codex")
        self.config["supervisor"]["lane_harnesses"] = ["agy"]
        table = lm.parse_table(lm._with_defaults(CONFIG, self.config))
        self.assertNotIn("codex", table)
        self.assertEqual(table["claude"]["consult"], ["claude-fable-5-2"])
        self.assertNotIn("claude-fable-5-2", lm.loop_models(table, "claude"))


if __name__ == "__main__":
    unittest.main()

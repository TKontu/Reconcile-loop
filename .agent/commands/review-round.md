# review-round

Read project AGENTS.md and `.agent/config.toml`; follow [the protocol](../../SPEC.md).

Read `round.py status ROUND`, original packets, result files and pinned PR diffs. Verify the actual
PR head matches the submitted head, the PR’s source branch matches the assigned branch, and the
candidate contains the pinned assignment base in its ancestry. Also verify every required check in
the assignment/config ran on that head. A list of passed checks may still omit a required gate.
API errors mean unknown status. A blocked result has no reviewable candidate; read its recorded
reason and resolve the blocker or explicitly cancel the assignment.

Compare behavior with the target and acceptance. Check concrete failure cases, scope, default changes,
production connections (each new public symbol has its named caller or an explicit "unwired by
design" item), and resource/scale limits when relevant. Keep review proportional to risk;
multiple agent panels are optional ([pr-verdict](pr-verdict.md) describes one). Record findings with locations and evidence.
Prefer a reviewer from another model family than the executor: when `[supervisor.models]` lists two
or more harnesses, `python3 scripts/loop_models.py reviewer <executor harness>` names another
harness and its model; with one harness, or no table, review on the same one. Start that reviewer
with `python3 scripts/loop_models.py run <harness> --role review -- <flags> "<task>" > <verdict file>`.
For agy the flags are `-p` and no permission flag: an agy review gets its own read, build and test
allow list. Claude and Codex take their usual print and unattended flags (Codex: `exec`). If it cannot
start or is refused, review on the builder's family and say so in the dashboard
(`note --kind issue --text "cross-model review fell back: <why>" --ref <PR>`).

In a repo with `[goal]` in `.agent/config.toml`, classify each finding. Blocking: it breaks the
acceptance, a contract or the clean-room rules, or it reproduces inside the assignment's declared
operating envelope. Everything else is residual. Only blocking findings are fixed. At most two
repair rounds per PR or assignment (`round.py record` refuses a third repair result without
`--ruling`): after two, merge with the residuals filed as one follow-up item if the gate is green,
else park it.

Return ready, needs-fix or blocked, with a head-bound review reference. For repairs, send a bounded
request without silently changing the assignment. A new result invalidates the old review. Skipped
or unavailable required checks cannot count as passes. Do not merge during review.

The coordinator records the final reviewed-and-merged outcome only after the separate merge phase.
Review notes live in the PR or a tracked record, not a second editable status registry.

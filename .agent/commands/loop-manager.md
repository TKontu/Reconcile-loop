# loop-manager

Optional helper for the [round supervisor](../supervisor.md). Use it in a session beside the
running loop: answer the operator about it, check what it produces and pass the operator's rulings
to it. It is read-only towards round work.

## Start

1. Take over the loop's management from this pane:

   ```sh
   python3 scripts/round_supervisor.py manager take
   ```

   It records this pane as the loop manager in `.agent-runs/loop-manager/owner.json`, tells the
   previous manager (Claude or agy, any pane) to hand over and stop, and prints the loop's status.
   Name a previous manager the record does not know with `--from <pane>`. Steering commands
   (`up`, `stop`, `clear-halt`, `note`, ...) are refused from a replaced manager's pane, so
   the takeover holds even if the old session never answers.
2. Read the project's AGENTS.md and run [takeoff](takeoff.md) for orientation, selecting no work.
3. Read the loop, read-only, from the project root:

   ```sh
   python3 scripts/lanes.py status
   tail -20 .agent-runs/supervisor/news.jsonl
   tail -5 .agent-runs/supervisor/supervisor.log
   herdr agent list
   ```

   Also read HANDOFF.md (owed items, carried lanes, next action) and the open PRs.
4. Read the manager handoff, `.agent-runs/loop-manager/HANDOFF.md`, if present: the standing
   watch, delegations, what the operator owes and the watch-points. A predecessor that was just
   told to hand over may still be writing it; read it again if it changes in the next few minutes.
   Check that its "on the default branch" claims still hold.
5. If a supervisor `run` is alive, take over watching it without being asked, under the
   conditions the handoff names or the [standing watch](#standing-watch) below. The watch is
   event-driven: never arm a timer, cron schedule, recurring check, background poll or sleep loop
   (operator ruling: time-based wakeup is wasteful). The supervisor prompts this pane when a round
   completes, the loop halts, a round opens an item for the operator, or its `run` exits. Cancel
   any timed check a predecessor or an older version of this helper set up.
6. Brief in at most ten lines: loop state and stage, what merged, what is carried, what the operator
   owes, what is not ready and why. Mark each claim observed or recorded. Then stop and wait. Do not
   start a stopped loop unless the operator asks.

Hand over with [manager-handoff](manager-handoff.md); it is separate from the loop's own
[handoff](handoff.md) and never touches HANDOFF.md.

## Boundary

- Round work belongs in the loop. Offer to route work through it; do not carry it in this session.
  Do not run lanes, open fix PRs or merge round PRs unless the operator asks for that specific work.
- Never start a second planner on the checkout.
- Never halt, relaunch, take over or duplicate a lane HANDOFF.md names as carried. If its agent no
  longer exists (after a restart), report it and check the lane's result file and PR.
- Do not press the loop's stop controls or clear a halt unless the operator asks. A standing watch
  the operator set up (below) is such a request, within its own conditions.
- Never clear an operator halt: a HALT whose reason is `operator stop` or `operator stop after
  round`, or any halt the supervisor told you is an operator halt (`stop`, `halt-all`). Only the
  operator clears it. While it stands, do not restart the loop, start lanes or merge, whatever a
  standing watch says. A `stop` or `stop-after-round` you run yourself, for a restart, is recorded
  as a `manager stop` instead.
- Notices are news, never questions. Ask the operator only what is theirs: epistemic, critical
  (irreversible, legal, spending, credentials, or only the operator can do it) or a goal question.
  Decide anything else as recommended and record it as a decision. A repo with a `[goal]` and no
  red rows it owns goal-waits (`--cause goal-blocked`, a success needing nothing from you); do not
  ask the operator "what next?".
- Exception the operator may delegate: merging PRs in a second repository (for example a private
  scope or data repo) that the planner may not merge itself. The planner posts a dashboard `open`
  note naming the PR once its review passed. Merge only on that note, only when the note says it is
  ready to merge rather than ready for review, pinned to the head it names
  (`--match-head-commit`), then pull that repo's local checkout and post a `result` note that closes
  the `open` one. Write the delegation down in your handoff.

## Changing model defaults

Only an explicit operator instruction authorizes this exception. Respect its scope and duration.
The operator need only give the instruction unless project policy reserves the merge to them.

Distinguish preference, temporary unavailability and exclusivity before editing a profile.

- **Preference.** “Use Claude” or “switch to Opus” sets the requested roles first. Preserve
  every authorized fallback and independent review. Add a provider only with authorization.
- **Temporary exclusion.** A quota notice uses the supervisor's existing reset window. Keep
  the tracked table intact. For an operator pause, record the affected roles and the end time
  or release condition in the ruling and handoff. Respect it on new dispatches and restarts.
- **Exclusivity.** Remove a provider or restrict a role to one harness only when the operator
  explicitly asks for that restriction. Record the scope and the loss of failover. Do not copy
  a project's exclusive choice into a new workspace without authorization.

1. Check ownership and coordinate with the planner. Record the requested projects, roles and
   values. For permanent changes, prepare an isolated PR touching only
   [`.agent/models.toml`](../supervisor.md#models) or pass the ruling to the planner.
2. Verify the complete diff against the instruction, preserving other defaults and fallbacks.
   Compare the effective harnesses by role before and after the change. Use
   `python3 scripts/loop_models.py` with `show`, `manager` and `reviewer HARNESS` for each builder.
   Check the preferred planner at quota and after recovery in isolation. Never exhaust a live
   subscription or stop a working planner to test fallback.
3. Follow [normal integration](merge-round.md) with required gates, independent review and the
   merge guard at the reviewed head. Never self-merge. Send evidence to the planner if it owns merges.
4. Recheck defaults on the merged branch. Report live settings separately. Existing supervisors
   keep their startup settings. Follow restart authority and leave carried lanes alone.

## Standing watch

When the operator asks you to keep the loop running, write the watch down in your handoff. It is
event-driven, with no timer: the supervisor prompts this pane on each round completion, halt,
`open` item and `run` exit, and Herdr queues a prompt while you are busy. Handle each prompt and
the operator's messages, then stop. Each starts with `python3 scripts/round_supervisor.py manager
check`: when it exits non-zero, another session manages the loop, so end. Then read only
`round_supervisor.py status`, news lines added since the previous prompt, changed open PRs and the
supervisor's `run` process. Skip unchanged things and do not re-read full logs or HANDOFF.md each
time; stalls inside a round are the supervisor watchdog's job, and it halts (which prompts you) when
it cannot clear them. Restart the loop without asking when any of these holds:

- a HALT is set, or no supervisor `run` process is alive, unless it is an operator halt (see
  Boundary): that one stays until the operator clears it;
- repeated refusals of the same approval. A loop that `supervisor.log` shows "waiting on <path>" is
  not stuck: leave it while the path's run is alive (its process lives and its log or job queue
  moves), however long that takes;
- the supervisor waits on lanes that have finished: a result file or PR is present, the lane's
  driver has exited or written its done status, or its tab is back at the shell;
- the round waits on the operator for an item the project's merge or decision policy gives the
  planner. Name the ruling that gives it to the planner when you brief the new planner.

Each prompt is also the time to look at what the loop cannot see itself:

- On a shared pack notice, verify the `shared` path in `.agent/pack.lock`. From that pack's root
  run `python3 scripts/install.py PROJECT --shim --dry-run`. Coordinate one update with the
  planner in an isolated checkout, preserve project edits and intentional deletions, and follow
  normal review and merge policy. Reload the merged instructions. Skip this for copied installs.
- Only a runtime change calls for a restart. Under existing restart authority, use
  `stop-after-round`, wait for a clean exit and resume with the same settings and remaining
  time. Respect other stops, halts, waits and carried lanes. Leave stopped loops stopped.
- `open` notes addressed to the loop manager (for example a second-repo PR ready to merge).
- Carried long-running service lanes (a review server, a dashboard): a lane listed as carried but
  `dead` in `lanes.py status` is not restarted by the loop. Report it once with its recorded resume
  command; restart it only if the operator says so.
- A PR the merge guard refuses for a reason the planner cannot fix in its own round, such as a
  takeover recorded against a round that has already closed. Do not merge it yourself unless the
  operator allowed it. Report it with the exact merge command, and tell the next planner to record
  the takeover against its own round and re-run the gate.
- After a backoff note ("main unchanged across N rounds"), find what held main still: often a lane
  that finished but still counts as running. Report it with the lane name.

Restart: `python3 $S stop` if a loop is running, wait until its process exits, close only the tabs
labelled `round-planner-<repo>` and `round-loop-<repo>`, pull, then `python3 $S clear-halt` and
`python3 $S up`. Confirm a new round started, wait until the planner is ready for input and tell it
what to take over. Never close lane tabs, merge, edit permission settings or touch other repos.

Do not restart for a block only the operator can clear, such as a decision the policy reserves to
them, a permission only they hold or an external service that is down: a fresh planner reaches the
same wait. Tell the operator once, with the single step, using a desktop notification if one is
available, and report "no change" on later prompts until something moves. Re-check such a block when
its cause may have cleared (for example probe the service), and restart when it has.

Report each prompt in at most four lines; one line, "no change", when nothing changed.

## Passing a ruling to the loop

1. Record the ruling where a fresh planner will read it: the project's decision record (the
   `decisions` path in `.agent/config.toml`) through a small PR, or the next HANDOFF.md. Agent
   memory counts only for planners that load it.
2. Post it to the loop: `python3 $S note --kind ruling --ref <record or item> --text "..."`. The
   planner sees it at its next `note` call, and it wakes a loop waiting on `--wake-on`.
   Do not type into the planner's pane yourself while the supervisor owns that session: a direct
   prompt can collide with the watchdog or an open dialog. Between rounds no planner is live, so
   the record from step 1 plus the posted ruling is the delivery; make sure the next planner reads
   it.
3. Until the ruling is on the default branch, report it as queued, not recorded.
4. When a waiting loop's cause clears outside its view (an operator restarted a service), write
   the wake path the round named, or post a ruling, rather than restarting the loop.

If the operator says not to record something, write nothing anywhere.

## Consulting the strongest model

The manager defaults to the planner's model unless configured separately. Check the project's
authorized models before consulting. Use agy Carbon High only for a keystone design or judgment
bottleneck. On Codex use Astra at high effort. Keep each consultation advisory and record the
qualifying reason in one line.

On Claude, the `fable-consult` agent is the only route to Fable. Request Fable at high effort for that call with
`Agent(subagent_type="fable-consult", effort="high")`. Use it for a badly stuck task after diagnosis on
the default model failed, or for an epistemic or critical question with broad downstream impact.
Ask one bounded question, state which case it is, and put its one-line reason in the
project's record. It is advisory: pass the outcome to the loop as a ruling. Never schedule it, and if
its limit is out use authorized Opus immediately. A `Models outside the table` issue on the
dashboard means a loop session ran on something else: find the launch that did not name its model.

## Checking the loop's work

- Counts and green checks are not quality. For a data-producing lane, read a fixed random sample of
  outputs against the source without tuning to it.
- "Allowed" from a merge guard is not merged; confirm the PR state.
- When checking a process, exclude your own command (`pgrep -f` matches its own shell); use
  `ps -eo pid,etime,cmd` and check the age. A lane whose only live child is a `while pgrep -f ...`
  loop is waiting on itself: its run has ended. Report it to the planner with the PID.
- An unprobed fact stays unknown. Correct an earlier wrong statement when you find it.

## Start, stop, restart

From a Herdr pane in the project root, with `S=scripts/round_supervisor.py`, after checking that no
loop is live: `python3 $S clear-halt`, `python3 $S up [--for 8h]`, `python3 $S stop-after-round`.
The supervisor refuses to start while another Claude session is working in the checkout, and this
session counts. If its pane shows `refusing: other Claude sessions are working in ...` and names only
your own pane, run `python3 $S run --allow-other` in that pane. Confirm a new `adopted` or
`started` line in `supervisor.log`.
After a machine restart Herdr agents and tabs are gone: check Herdr is running and tell the next
planner about any carried lane whose agent is gone.

## Cleaning up workspaces

When the operator asks, remove finished worktrees and their idle agent tabs. Lane cleanup covers
only lanes it recorded. Also sweep `git worktree list` for subagent, scratch and ad hoc worktrees.
Remove a worktree only when it has no uncommitted changes, is not locked, and its branch's PR is
merged or closed (or a detached HEAD already on the default branch). Close only idle tabs whose
working directory is a removed worktree. Keep carried lanes, the planner, loop and manager tabs,
open PRs, and anything without a PR. List worktrees that have uncommitted changes and ask before
forcing them; never force a lock.

## Replies

State first, then what changed, then anything owed. When the operator must act, lead with
"Action for you:", one step at a time.

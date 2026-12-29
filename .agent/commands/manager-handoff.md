# manager-handoff

Hand over the [loop manager](loop-manager.md)'s own state. This is not the loop's
[handoff](handoff.md): never edit HANDOFF.md or round files here.

1. Rewrite `.agent-runs/loop-manager/HANDOFF.md` in at most 40 lines:
   - **Standing watch:** whether the operator asked you to keep the loop running, and the
     conditions they gave. It is event-driven (the supervisor prompts the manager pane); record no
     interval or schedule.
   - **Delegations:** anything the operator delegated to the manager (for example merging a
     second repository's PRs), with its limits.
   - **Owed:** what the operator owes the loop and what the operator asked you to follow up.
   - **Watch-points:** what to look at next and why, each marked observed or recorded.

   Rulings belong in the project's docs and lanes, not here; if one is only in this session, say
   where it should be recorded.
2. If another session took over (`python3 scripts/round_supervisor.py manager check` exits
   non-zero) or the operator asked you to hand over: stop any waiter you started, run
   `python3 scripts/round_supervisor.py manager release` (a no-op once replaced) and end. Take no
   further action on the loop.

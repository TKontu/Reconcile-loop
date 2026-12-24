# Field notes

What running this loop on real projects has produced, and the failures that shaped it. Figures come
from the projects' own records and GitHub, as of 2026-12-23. Linked PR numbers are in this repository.

## Where it runs

| Project | Stack | Using the loop since | Merged PRs since then |
| --- | --- | --- | --- |
| [particlesimulation](https://github.com/TKontu/particlesimulation) | Rust and CUDA, Python tooling | 2026-12-10 | 390 |
| [embed-write](https://github.com/TKontu/embed-write) | Python, ML models | 2026-11-23 | 1,783 |
| [domain-mapper](https://github.com/TKontu/domain-mapper) | Python | 2026-11-25 | 1,608 |
| Iknos (private) | Python, TypeScript | before this repository; counted from 2026-09-26 | 2,930 |

That is about 6,700 merged PRs in four repositories. The counts include every merged PR, whoever
opened it, and a count says nothing about quality. Each project has run the unattended
[supervisor](../.agent/supervisor.md), usually with several executor lanes in parallel, and reviews
and merges through its own gate.

One measured result: particlesimulation's solver runs its benchmark case (`mixed_2mm`, on an RTX
A2000) at 0.226 GPU-hours per simulated second, against 11.65 with the default settings, about 51
times faster. The gains are opt-in solver options; the defaults are unchanged. Each step had to pass
accuracy gates fixed before the run. The final combination passed the project's official small-case
set (39 checks, no new failure). Some of the steps are bit-identical to the code they replace;
others work in single precision and differ by a few units in the last place. The project's own
record notes that the code reading and the proposals were made by language models and that no
expert has reviewed them. Source:
[M1-115](https://github.com/TKontu/particlesimulation/blob/main/backlog/items/M1-115.md).

## Failures that shaped the design

**Agents report work as done before it is.** A PR is not a merge, and a merged change behind an off
flag has never run. A round closes only when its outcomes are reconciled into the backlog, and a
behaviour item completes only with a reference to a run that exercised it ([#1](https://github.com/TKontu/Reconcile-loop/pull/1), [#3](https://github.com/TKontu/Reconcile-loop/pull/3), [#13](https://github.com/TKontu/Reconcile-loop/pull/13)).

**A merge lands a head nobody reviewed.** Reviews are bound to an exact commit.
[`scripts/merge_guard.py`](../scripts/merge_guard.py) merges only that commit, refuses while CI is
unfinished, and leaves operator-owned paths to the operator ([#16](https://github.com/TKontu/Reconcile-loop/pull/16), [#20](https://github.com/TKontu/Reconcile-loop/pull/20), [#21](https://github.com/TKontu/Reconcile-loop/pull/21)).

**Watching sessions poll themselves into cost.** One long-lived loop-manager session used 193
million tokens over 3,955 calls, mostly re-checking the supervisor's status against a 400k to 900k
token context. Manager sessions now run one recurring check at the longest useful interval and stay
short-lived. Rulings reach the planner through one path, the supervisor's notes ([#24](https://github.com/TKontu/Reconcile-loop/pull/24)).

**A usage limit looks like a stalled planner.** In 14 days, all 12 recycled rounds across the
projects were usage limits, and three loops halted on the same path. The supervisor now reads the
reset time from the limit notice and waits until then. A nudge that could not be delivered no
longer counts as silence ([#25](https://github.com/TKontu/Reconcile-loop/pull/25)).

**A stuck loop either halts or retries blindly.** Repeated recycles, a default branch that does not
move, or a planner's halt now start a diagnosing round first. The same cause left unresolved twice
halts for the operator ([#17](https://github.com/TKontu/Reconcile-loop/pull/17), [#18](https://github.com/TKontu/Reconcile-loop/pull/18)).

**Every session inherits the user's default model.** When that default was the most expensive model,
planners, lanes and their subagents ran on it without anyone choosing it. One table in
`.agent/config.toml` now names the models of each role, the supervisor and lanes refuse any other,
and an audit of the transcripts after each round reports anything outside the table. The strongest
model is reached only through one deliberate consultation agent ([#26](https://github.com/TKontu/Reconcile-loop/pull/26), [#27](https://github.com/TKontu/Reconcile-loop/pull/27)).

## What this does not show

- No independent party has reviewed these projects' results. The loop records evidence; it does
  not make the evidence correct.
- The figures above are the projects' own measurements, made and recorded by agents in rounds.

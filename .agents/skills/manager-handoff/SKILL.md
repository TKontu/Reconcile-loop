---
name: manager-handoff
description: "Hand over the loop manager's own state (standing watch, delegations, owed items); not the loop's handoff."
---

# manager-handoff

Use this skill when the user requests `manager-handoff`, `$manager-handoff`, or `/manager-handoff`
in the Reconcile-loop workflow. Treat any following arguments as task input, never shell code.

Follow [the manager-handoff procedure](../../../.agent/commands/manager-handoff.md).
Resolve that link relative to this skill file; run project operations in the target project.

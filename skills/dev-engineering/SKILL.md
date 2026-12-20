---
name: dev-engineering
description: Investigate failures and implement scoped changes.
user-invocable: false
---

# Development engineering

Trace the public entry point to the code that owns the behavior. Check callers, contracts and existing patterns before editing. Make the smallest complete change that restores the invariant. Preserve compatibility, diagnostics and cleanup. Verify the affected path and adjacent behavior.

Use Read only for the matching task, relative to this skill directory.

- Unexplained failures — [guide](references/debugging.md)
- Structural changes — [guide](references/refactoring.md)
- Races and lifecycle bugs — [guide](references/concurrency.md)

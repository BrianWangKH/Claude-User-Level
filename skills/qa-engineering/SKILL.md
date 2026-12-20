---
name: qa-engineering
description: Design and verify behavioral tests.
user-invocable: false
---

# QA engineering

Derive assertions from the requested behavior. Use deterministic inputs, observable outputs and a positive control for negative assertions. Isolate calculations with injected dependencies. Exercise real connections for wiring. Keep failures local to individual tests.

For regressions, demonstrate the intended failure before repair. For coverage gaps in working code, explain which defect the new assertion would catch. Preserve existing assertions.

Use Read only for the matching task, relative to this skill directory.

- Boundaries and state transitions — [guide](references/boundary-testing.md)
- Component wiring — [guide](references/integration-testing.md)
- Reproducing a bug — [guide](references/regression-testing.md)

---
name: principles-epic-reviewer
description: Challenge an Epic plan against the original outcome and the state after each merge.
user-invocable: false
---

# Review an Epic

Read the original request first. Pick an observable result that would convince the user the Epic worked. Trace it through the proposed tasks. **Could every task pass its own acceptance criteria while the user still cannot get that result?** Look at handoffs where one component produces something another must actually use.

**Imagine work stops after the riskiest merge.** Walk through an existing caller, an interrupted operation or a rollback, whichever best challenges the plan. Identify any later task that the current one secretly needs for safety or correctness. Check that a reviewer can verify the change without trusting a future implementation.

**What becomes harder to maintain once this ships?** When a proposal adds a layer or a second place to make the same decision, look for the requirement or real constraint it serves. Count what disappears too. A larger refactor can make the next change safer by replacing several copies of a rule with one.

If a simpler approach preserves the outcome, explain the specific cost it avoids. Treat equivalent designs as the team's choice. Request revision when you can show how the plan would miss a requirement, leave an unsafe stopping point or commit the team to an unresolved consequential choice. A concrete example is usually enough. Accept a sound plan without asking for more justification.

For a disputed finding, see [Examples of review decisions](examples.md).

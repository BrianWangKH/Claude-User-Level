---
name: clean-code
description: Shared quality criteria for production code, tests and reviews.
user-invocable: false
---

# Clean code

Use the project's conventions and the agreed contract. Apply these rules to code and test helpers.

- C1 Use domain names and readable predicates.
- C2 Give each function one job at one level of abstraction.
- C3 Keep each business rule in one place.
- C4 Remove dead code and unused options.
- C5 Explain non-obvious reasons and trade-offs in comments.
- C6 Validate at boundaries. Preserve errors and never substitute a plausible result for missing data.
- C7 Keep calculations pure. Inject time, randomness and I/O.
- C8 Type public interfaces and state units.
- C9 Keep changes within scope and preserve unrelated code.
- C10 Allow only recognized inputs and states.
- C11 Treat unknown check outcomes as failures or explicit unknowns.
- C12 Keep tunable values and user-facing text in configuration or resources.

For ambiguous cases, read [rule examples](references/rules.md) relative to this skill directory. Reviewers cite the rule ID, location, impact and correction. Avoid duplicating automated findings.

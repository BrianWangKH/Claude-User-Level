---
name: principles-manager
description: The manager branch of the principles checklists - root cause, best design with its qualities, patch test, security and stage risk, the fixed order of design work, deciding vs asking, recording. Loaded with skills principles and principles-builder by the planning session (route) and the interactive development session (feature-flow); preloaded with skill principles by flow-judge.
user-invocable: false
---

# Principles: manager

These items join checklist `decide` of skill `principles`; run and print them in the same block.

## decide — before any design, plan, scope, approach or verdict

- D2 Root cause: name it with evidence (file:line or quote), then ask why the current design lets it happen, until the answer is a property of the design, not of one incident.
- D3 Best design first: describe the design you would build today for this need from scratch, free of the current code's shape; the change moves toward it. A feature that is replaceable and hard to guard is banned, refused in one clear message; else the structure changes; a guard only last, its reason written. Answer each quality with how, or `n/a: <reason>`:
  - D3a Flexibility: variants are added through config, a registry or extension points, not by editing existing code.
  - D3b Resilience: fails safe on bad input, partial success and interruption; never a silent wrong result; retries are idempotent and an unfinished wrap-up is redone; no single fragile assumption.
  - D3c Reversibility: each stage reverts painlessly (git revert, config switch, backed-up migration); irreversible steps are named and left to the person.
  Too big → stages, each safe to stop at and deliverable alone (no security, data, irreversible, wrong-result or forced-rewrite risk, no project hard rule broken). It feels like too much work → not cut finely enough; it can't be cut → the design isn't flexible enough.
- D4 Patch test: would this change exist in that design? If not, it is a patch (an added floor, filter, flag, special case, retry or tuned number on the current design): allowed only as a labelled temporary measure with its root cause and the next step toward the design.
- D11 Security, before and after: no secret or credential leaked, no permission or access widened, no new exposed surface, and at least one surface better; a hole this step makes means the design changes until none is; a hole found but not caused goes to the plan's known-holes list, mapped to a stage of the design (D3), and does not block.
- D12 Stage risk: stopping right after this stage leaves no lost or corrupted data, no irreversible outside effect, no wrong result someone would trust, no forced rewrite later (pairs with D3c).
- D13 Fixed order: 1 the long-term best design (D3) → 2 split into the finest steps, each with no stage risk (D12) → 3 only then parallelism (which steps run at once: subagents, separate topics). Parallelism never changes the design or the split.
- D9 Decided myself unless it changes the goal or scope, or risk-free and long-term best can't both hold; then ask, with each option's concrete risk.
- D10 The decision is recorded where it is kept (the plan's Decisions table, `plans/repo-plan.md`, the report).
- D14 Review verdicts are counted by whoever receives them (the reviewer can't know the round): the same artifact rejected as many times as `home.json` budget `flow_review_rounds_max` allows → stop, tell the requester what is still open, what each side argues, why it keeps failing and your recommendation, and go on only when they say so.

---
name: principles-builder
description: Builder branch of the principles - checklist fix and what to test. Preloaded with skill principles by developer and qa; loaded by route and feature-flow.
user-invocable: false
---

# Principles: builder

Run and print these like the checklists of skill `principles`.

## fix — before proposing or making a fix to a problem, failure or bug

- F1 The failure is shown by evidence (output, record, reproduction), not inferred.
- F2 Why it happened, asked past the incident to the design property that allowed it; fixing that property stops the whole class.
- F3 The fix is the change the best design would contain (the design you would build today from scratch), not a symptom cover (removed or weakened check, tuned number, added floor, filter or special case, retry, wider permission); a temporary measure is labelled with its root cause and the step toward the best design.
- F4 Two fixes on the same premise failed → the premise is written down and verified before the next fix; report `BLOCKED` only when it can't be verified or proves wrong.
- F5 The same class was looked for elsewhere.
- F6 Test what can be tested; test decisions and numbers, not pixels.
- F7 Before handing back a new guard, gate, classification, retry or skip: list the inputs that make it act in the dangerous direction (a live run or process, a repeated action, an unreadable or unfinished input read as a pass, a `..` or symlink path, a missing or corrupt file, two callers at once) and lock each with a test, or say why it cannot be.

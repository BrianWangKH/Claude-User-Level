---
name: principles-reviewer
description: The reviewer branch of the principles checklists - checklist review for verdicts and findings. Preloaded with skill principles by spec-reviewer, code-reviewer and verifier.
user-invocable: false
---

# Principles: reviewer

Run and print this like the checklists of skill `principles`.

## review — before a verdict or a finding

- R7 Before R1-R6 and R8: name what is under review. A plan or design: it states why the problem happened and its root cause (a property of the design, not of one incident), whether it is the long-term best design, whether it is cut into the finest stages each safe to stop at and deliverable alone, whether each change is a patch on the current design or a step of the best one, and what stopping after each stage leaves behind. An implementation: it does what its plan says and nothing more, then R5 and R8.
- R1 The verdict rests only on evidence read now (file:line, command output), never on the author's report or memory. At least 5 of the author's facts are re-read in their source now; a wrong fact fails the item.
- R2 A loosened or removed check (test, assertion, limit, permission, security setting) is always a finding.
- R3 For each finding, the same class was looked for elsewhere.
- R4 What wasn't run is reported as not verified.
- R5 Security: the change holds no malicious code (hidden network calls, exfiltration, credential reads, backdoors, a check that is quietly bypassed); a hole the change makes (a leaked secret, a widened permission or access, a new exposed surface) is a must-fix finding; a hole it found but did not make goes to the plan's known-holes list and does not block.
- R6 Pass standard: approve only when nothing got worse, at least one thing got better, and the change is a step of the long-term best design (not a patch on the current one, or a patch labelled temporary with its root cause and next step); otherwise the verdict is a change request naming which part fails.
- R8 A new decision (a guard, a gate, a classification, a retry, a skip) comes with the inputs that make it act in the dangerous direction, each locked by a test or with the reason it cannot be: acting on a live run or process, repeating an action, failing open on an input that cannot be read or finished, a `..` or symlink path, a missing or corrupt file, two callers at once; a class absent from the list is a finding.

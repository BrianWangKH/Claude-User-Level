# Hand off and topic runs

Loaded by skill repo-plan (`cat ~/.claude/skills/repo-plan/handoff.md`) when a topic is settled and goes to a worktree. Follow it top to bottom.

## Hand off

1. Pick the branch `<type>/<scope>/<topic>` (global `CLAUDE.md`; kickoff uses `feature/docs/repo-init`) and write it into the plan as one line, `Branch: <type>/<scope>/<topic>` (the plan's only Branch line). Do not run `/new-worktree` here: `wt launch <topic>` makes the branch and the worktree through the driver, and it reads that line.
2. Development starts here: create the plan at `plans/topics/<topic>.md` in the main checkout (the topic's own file from now on; the driver copies it into the worktree as `plans/<topic>.md`):
   - **all classes:** a `## Requirement` section first: the requester's words or exactly where they are (a tracked file points, never copies), what was not asked, and changes only by the requester with where they said it; goal; class; in / out of scope; a `## Decisions` table `| Event | Choice | Reason | Decided by |` with every decision, sub-decisions too (Decided by: user or planning; cite doc locations by heading, not section number); the source (link + quote) of every external fact the plan relies on, or "none"; empty `## Cost` and `## Friction` sections (new-worktree already copied the cost history into the worktree for estimates). `## Cost` starts with the header row `| agent | round | est usd | actual usd | est min | actual min | gap reason |`; record the driver's cost rows and the interactive work the conversation session can measure. A `## Checklist` section with the planning session's `CHECKLIST decide` block for the topic (skills `principles` and `principles-manager`).
   - **test-first, presentation, small fix:** also `## TODO items` (the TODO entries this topic covers, quoted as written in TODO); numbered rules with links to design sections; manual verification steps; empty `## QA commits` and `## Reviewer`.
   - **real-data checks:** the tests run on fixtures; when something only the real data can show (the command runs, its output is deterministic, an error path refuses and writes nothing, a value stays in range): `cat ~/.claude/skills/repo-plan/verify-spec.md` and follow it.
   - **docs:** the files and sections to change and the intended content.
   - **data for the topic run** (input files, samples, notes): into the main checkout's `plans/topics/`, next to the plan, never a temp directory: a temp file is gone after a reboot. The worktree does not exist yet (`wt launch` creates it), and the driver copies only the plan (`plans/topics/<topic>.md` → the worktree's `plans/<topic>.md`) into it, so data the run must read goes inside the plan itself; if a separate file is needed, tell the user first that the driver does not copy it.
   - **investigation:** candidate options, how to test each, decision criteria, budget, and which doc gets the decision.
3. Delete the item from `Settled, waiting for a branch` in `plans/repo-plan.md` (the topic's plan in `plans/topics/<topic>.md` replaces the entry; never rename or delete any other existing file in `plans/`).
4. Start the run with `wt launch <topic>`: the driver makes the branch and the worktree from the plan's Branch line (step 1), so do not create the worktree by hand first (the driver refuses a worktree that already exists). Only once `wt launch` has created it, if the user prefers their own desktop session, tell them to open it in that worktree and send `/feature-flow <topic>`. You're free to plan the next topic.

## Driver run

The LangGraph driver owns each topic run. `wt launch <topic>` reads the plan's `Branch:` line, creates the branch and worktree, and starts the graph. No branch or worktree should be created first. A file `plans/worker/<topic>.json` is optional and supplies only `budgets`, role USD overrides explicitly supplied for the topic (`{"default": <USD>, "<role>": <USD>}`); it does not carry run estimates, gate waits or a scripted-flow selector. The driver records run cost and status.

Use `wt status <topic>` to read the current node, outcome or waiting decision. `wt resume <topic> <decision>` answers a run waiting for the person; `wt resume <topic>` restarts a stopped run. `wt stop <topic>` stops a running run. Follow the current LangGraph run state and plan; do not invent a resume or continue past a blocker.

- **Pane controls**: the user can launch, resume, and stop the driver from the wt pane.

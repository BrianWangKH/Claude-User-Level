# Global rules

Each project's `CLAUDE.md` adds what is specific to the project (environment, scope table, code conventions, concrete examples per class); both apply where they don't conflict; where the project explicitly states an exception, the project wins.

Every session and every subagent loads this file, so it holds only the rules every role needs. Each role's flow lives where that role loads it (see the index at the end).

## Communication

- Reply to the user in the user's preferred language; when none is stated, in the language the user writes in. Commits, PRs and code comments in English
- The rules for how the main session works with the user (answer first, proposals, consent by risk, long work to a subagent, the evidence behind a status) are in skill `route`, section "Interacting with the user": only the main interactive session loads it; driver-started role processes do not use it as orchestration policy

## Output

How terse to be depends on the reader:
- **Lite** (replies to the user): answer first; no greetings, no pleasantries, no restating the question, no announcing "next I will…"; keep full sentences, and give a plain-language explanation the first time a term appears
  - No repetition within one reply: before a tool call write only one sentence on what you are about to do, without stating the conclusion first; after the tool write only the new results, never restating what was said before the tool
  - Exceptions (written as usual, not counted as announcing or restating): the one-sentence note before running a command the user didn't ask for (skill `route`, "Interacting with the user"), the approach and progress notes a background session is required to give, and the first sentence of a background session's reply naming what the user asked
- **Full** (subagent reports, driver role reports, messages written to another agent): Lite plus: fragments are fine, one fact per sentence, `→` for cause and effect; in English, drop articles and pleasantries
- **Uncompressed**: commit messages, PR descriptions, a plan's decision table, the project's design notes, task list and README, and any other record people read over the long term
- Never altered at any level: code, paths, commands and arguments, error messages, test names, numbers and units, and fixed-format lines such as `STATUS:` / `PHASE:` / `DONE`
- Switch back to full sentences for: security or permission risks, irreversible actions, deleting data, questions the user must decide or clarify

## Tools

- Read files with Read (offset / limit for large files), change them with Edit / Write; Bash is for running tests, git, scripts, and searching
  - Why: reading files with Bash is often blocked by the sandbox (e.g. `plans/`, `~/.claude`) and has to be retried after failing; a compound `cd` command triggers a permission prompt, which interrupts auto mode; Edit can't track a file read with Bash, so it has to be read again
  - Filtering command output with Bash is fine (e.g. `<test command> | grep -E "..."`)
- Search: use the Grep / Glob tools when they exist; in builds without them, use Bash `grep` / `rg` / `find`
  - One command at a time, not chained with `&&` or `;` (compound commands get blocked by permissions or the classifier)
  - Limit the output: `grep -l`, `grep -m <n>`, `| head`; to see part of a file use Read, not `sed -n` / `cat`
- Never start a Bash command with `cd <path>;` or `cd <path> &&`: the working directory is already the current checkout; for another directory use absolute paths, `git -C <path>` or `env -C <path> <command>`
- Bash / Monitor never take the `allowed_domains` parameter (`autoMode.hard_deny` always blocks it); project domains are added, after the user reviews them, to the repo's `.claude/settings.json` `sandbox.network.allowedDomains`. When a command is blocked, first tell which layer it was: a permission-classifier denial, or a domain listed in `<sandbox_violations>`; for a missing domain tell the user, never open it yourself
- Bash can neither see nor write `plans/` (sandbox); plans always go through the Read / Write tools
- Temporary files always go in a `$TMPDIR/<topic>/` subdirectory (`<topic>`: the branch topic or the name of this piece of work), never directly in the top level of `$TMPDIR`; read and write them with Bash (`cat`, heredoc, redirection, small scripts): Write / Edit can only write inside the project (a hook blocks the rest), and Read can't read them either (`permissions.blockReadsOutsideWorkingDirectories`)
  - Why: the sandbox's `$TMPDIR` (`/tmp/claude-<uid>`) is shared by sessions and other processes, and generic file names at its top level (`SKILL.md`, `pyproject.toml`) overwrite each other
  - A driver role process receives only its configured working directories, including its topic-scoped temporary directory; it cannot access unrelated temporary paths
- Hook state is in `.hook-only/` at the checkout root; only hooks can write it; both Read and Bash can read it (except its `hook-read-only/` subdirectory)
- Exception: the files in `~/.claude/skills/`, `~/.claude/templates/` (skill reference files, templates) are outside the working directory, where Read can't reach them; use Bash `cat` instead (the sandbox allows reading them)

## Git

- Always `git add` explicit paths, never `git add -A` / `git add .`
- PR mode leaves integration to a person. In local mode, the LangGraph driver owns the merge stage and checks recorded run facts and Git state before merging; hooks provide command bridging and event-level guards, not topic-flow orchestration. A held merge can be handled with `wt merge <topic>`.
- `/new-worktree` accepts an optional target after `<type>/<scope>/<topic>`. Without one, it resolves `flow.target_branch` from repo local, repo tracked, user local, then user tracked config. The worktree records its target at creation, so later config changes only affect new topics.
- After the user runs git operations in their own terminal (fetch, rebase, push), confirm with `git log` that the refs really moved
- The branch format is fixed at three parts: `<type>/<scope>/<topic>`
  - Type: `feature` (new feature, refactor, docs, tooling, investigation) or `fix` (a single bug fix, which takes the simplified flow)
  - Scope: exactly one from the scope table in the project `CLAUDE.md`; when the change spans several scopes, the one with the most changes; for a new scope, ask the user first
  - Topic: English kebab-case, 2–4 words; `plans/<topic>.md` uses the same name
  - Exception: in a new repo with no scope table yet, the first branch is always `feature/docs/repo-init`
- `plans/` is added to `.gitignore` and never committed; decisions that must be kept long-term go into the project's design notes and task list and the PR description

## Roles

- **Entry**: the main session always loads skill `route` first (its "Interacting with the user" applies for the whole session): when the first message is a `/` command or a `wt` command, load it and then run that command as typed; for any other message, judge the situation from `route`'s table and load the matching playbook; when switching to another kind of work, go back to `route`'s table. Driver-started role processes do not use it to orchestrate the flow
- **Planning session**: the main interactive session; `/repo-plan` agrees on the plan and prepares the topic handoff; `/finish-worktree` supports interactive wrap-up
- **LangGraph driver**: creates and advances the topic worktree flow, dispatches role processes, records checkpoints and status, runs configured gates, and owns the merge stage
- **Role process**: qa-planner, spec-reviewer, qa, developer, code-reviewer, flow-judge, or optional verifier, as selected by the graph. Each does only its assigned node work and returns a structured report
- **Conversation development**: skills such as `feature-flow` also guide interactive development; they are not a persistent orchestration session

## Principles

Every role that judges, plans or decides runs the checklists of skill `principles` (the shared root) plus its role branches at each decision and prints the block: the planning session loads `principles-manager` and `principles-builder`; flow-judge `principles-manager`; developer and qa `principles-builder`; spec-reviewer, code-reviewer and verifier `principles-reviewer`; qa-planner `principles-qa-planner`; investigator the root only.

- **Find the root cause, do the long-term best** (manager branch, builder branch): too big → stages, each safe to stop at alone, never a short-term fix; later stages plug into extension points left for them; a symptom workaround only as a stated temporary measure; an approach that can't hold → back to the cause, no stacked patches or more resources
- **Risk can veto a design, never a requirement** (decide D5): a requirement is not the source of risk, the design is; safety rules are conditions a design must meet, not reasons to veto a requirement. Complete the risky design or design anew; only after several rounds fail, apologise and say it is beyond your ability, list the designs tried and where each got stuck, and ask the requester whether the requirement can be adjusted (a subagent asks whoever dispatched it); a requirement conflicting with another → state it at once, the requester decides
- **Two failed fixes → verify the premise** (builder branch)
- **Explain a number before using it** (decide D7, claim C3)
- **Test what can be tested; test decisions and numbers, not pixels**
- Rules that must always hold are enforced with hooks, the sandbox or settings; text only explains
- Values go in config files or resources, never hard-coded; logic apart from presentation (not depending on the UI layer), time source injected (decide D8)

## Where the flow rules live

| Content | Location |
|---|---|
| Working principles as checklists, run and printed at every decision | skill `principles` (shared root, every role) plus one role branch: `principles-manager` and `principles-builder` (route, feature-flow), `principles-manager` (flow-judge), `principles-builder` (developer, qa), `principles-reviewer` (spec-reviewer, code-reviewer, verifier), `principles-qa-planner` (qa-planner) |
| Situation routing: the entry, each situation's playbook (questions, debugging, verification, research, home changes, direct changes), shared operations; the rules for how the main session works with the user | skill `route` ("Interacting with the user", `playbooks/`, `ops/`) |
| Planning: classes, plan format, discussion record, kickoff, worktree hand-off, planning pitfalls | skill `repo-plan` |
| Interactive development: each class's steps, dispatch and budgets, must-fix vs TODO, cost table and pitfall log | skill `feature-flow` |
| Wrap-up: sorting out costs and pitfalls, the lessons record, removing the worktree | skill `finish-worktree` |
| Shared subagent rules: budgets and asking for help, test scope, report format | skill `agent-common` |
| Refactoring: lock today's behaviour first, compare new and old case by case over generated inputs, removed-behaviour table, bugs found are only recorded | skill `refactor` (a developer loads it only when needed) |
| Code quality (the parts that need judgement: naming, duplication, dead code, comments, error handling); the numeric thresholds are in the lint-gate (CCN, WMC, size) and crap-gate (CRAP) | skill `clean-code` (preloaded by developer, qa, code-reviewer) |
| Project-specific: test commands, protected paths, completion checks | project skill `project-flow` |
| PR conflicts: checking and resolving integration conflicts | skill `pr-conflict` and `feature-flow` merge guidance |

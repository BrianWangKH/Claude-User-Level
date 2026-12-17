# Wrap up (every class)

Loaded from feature-flow `SKILL.md`, "Wrap up (every class)" (`cat ~/.claude/skills/feature-flow/wrap-up.md`), when the class steps reach the wrap-up.

1. Update the project's TODO yourself: the developer's "TODO changes" plus the reviewer's follow-ups. Agents never edit it, so parallel branches rarely conflict there.
   Search TODO for this topic (feature name, class names, notes like "decide when doing X") and tick or reword every matching line, including follow-ups that earlier branches left for this topic.
2. In one response, the project's completion check (project-flow) and `git status --short`. For a LangGraph driver run, use its recorded gate and merge outcome; do not infer a pass or merge from flow mode alone. Then commit with explicit paths, in logical commits (e.g. tests, implementation, TODO). Untracked entries that are sandbox placeholders (0-byte read-only files, or special files such as character devices, left at protected paths such as `.bash_profile`, `.zshrc`, `.mcp.json`, `.vscode`, `.claude/hooks`, `.claude/agents`; they appear in the session's own project directory): not changes, never staged. The one rule recognises them by traits, never by name: `~/.claude/scripts/sandbox_placeholder.py` (`suite-log.py` uses it).
3. After the last commit, in one response:
   - write `PR_DESCRIPTION.md` (untracked) **in English**, like commit messages, even when the plan and the conversation are in another language: changes, intentional behaviour differences, test coverage, what isn't automated, manual verification steps, follow-ups, the PR attribution line. If a commit is added later, update it.
   - complete `## Cost` and `## Friction`.
   - check for conflicts without creating a commit: `bash ~/.claude/scripts/pr-conflict.sh <topic> --local` (against the topic's recorded target branch; the worktree can't fetch). Output starts with `CONFLICT:`: load `merge.md` (`cat ~/.claude/skills/feature-flow/merge.md`, plus `agents.md` if your class didn't load it) and follow it before pushing. `OK`: no merge, even if the target branch moved.
4. Give the user the push command (worktrees never push themselves). Never merge.
5. Tell the user: if the PR later shows conflicts, run `/pr-conflict <topic>` from the main checkout; after the PR is merged, run `/finish-worktree <topic>` from the main checkout.

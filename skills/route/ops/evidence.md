# Operation: gather raw evidence

Look at the records yourself; a plan's or an earlier write-up's explanation is only a hypothesis.

| Question | Where to look |
|---|---|
| what a driver run did, how it ended | ask the user to run `wt status <topic>` and read the returned state, node and outcome |
| what a subagent cost, why it stopped | `<worktree>/.hook-only/cost/<id>.jsonl` (not `.start.json`), `.hook-only/budget/events.jsonl` |
| why a hook blocked | the refusal text and relevant reports under `.hook-only/gates/`, then the registered hook implementation |
| what changed in the repo | `git log --oneline <a>..<b>`, `git diff`, `git status --short` (untracked 0-byte read-only files and special files are sandbox placeholders, not changes; hooks recognise them with `~/.claude/scripts/sandbox_placeholder.py`) |
| which Claude Code version ran | the session transcript's `"version"` field (the user runs transcript scripts outside the sandbox) |

Rules:
- An unparsed or missing field is "unknown", not zero.
- Quote the line you rely on (path + the line), so the user can check it.
- Use the output from `wt status <topic>` to check progress.

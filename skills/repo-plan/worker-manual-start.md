# Starting a worker by hand

Used by `handoff.md`, "Worker", only in its "Without the hook" case (when that applies is written there). The planning session `cat`s this file and fills in the command.

Without the worker-control hook (no phase compaction: that is the hook's wrapper `run-worker.sh`), give the user exactly this, with `<topic>`, the run number `<n>` (1, then 2, … for each resume), `<tmp_root>` and absolute paths filled in:

```bash
claude auth status --text && cd <worktree> && mkdir -p .hook-only/runs <tmp_root>/<topic> && [ ! -L <tmp_root> ] && [ -O <tmp_root> ] && [ ! -L <tmp_root>/<topic> ] && [ -O <tmp_root>/<topic> ] && date -Is > .hook-only/runs/start-<n> && echo '{"minutes": <est_min>, "usd": <est_usd>, "cap": <usd>, "cap_minutes": <min>}' > .hook-only/runs/est-<n>.json && CLAUDE_WORKER_MINUTES=<min> claude -p "/feature-flow <topic>" --permission-mode auto --max-budget-usd <usd> --output-format json --add-dir <tmp_root>/<topic> --setting-sources user,project --strict-mcp-config > .hook-only/runs/result-<n>.json; echo "$? $(date -Is)" > .hook-only/runs/exit-<n>
```

- `<tmp_root>` is `headless_tmp_root` (`~/.claude/config/home.json` (`hooks`)) with `{uid}` replaced by the output of `id -u`. `--add-dir <tmp_root>/<topic>` gives the worker its own temp directory, as the hook does (`run-steps.py`): without it every read or write of `$TMPDIR/<topic>/` is denied (global `CLAUDE.md`, Tools). The four `[ … ]` tests stop the launch when the root or the topic directory is a symlink or another user's (the hook's `headless_tmp.py` refuses the same).
- `est-<n>.json` holds this run's estimate for `run-result.py` and `/finish-worktree`; the hook writes it when there is one. `<min>` and `<usd>` are the limits: the estimate's minutes and est_usd × `budget_headroom_factor` (`~/.claude/config/home.json` (`budget`)), as `estimate branch` prints them; `<est_min>` is the estimate's minutes itself.
- `--setting-sources user,project --strict-mcp-config` are `hooks.headless_claude_flags` (`~/.claude/config/home.json`), as every hook-started session gets them: no `.claude/settings.local.json`, no `.mcp.json` servers (settings.json denies `mcp__*` anyway; a project that needs one passes `--mcp-config` itself). Start by hand only when `git status --short -- .claude .mcp.json` and `git status --short --ignored -- .claude .mcp.json` show nothing uncommitted there: `wt launch` refuses otherwise, and this text must not be a way around it.
- `--output-format json` writes one result line when the run ends; no transcript is kept, so nothing large is ever read here.
- `exit-<n>` is always written (`;`), with the exit code and end time, also when claude crashes or is killed and writes no JSON.
- The run files live in the worktree's `.hook-only/` (agents can't write there, so the worker can't alter them) and are removed with the worktree; `/finish-worktree` copies the numbers into the cost history first.
- No `--permission-prompts none`: in `-p` a step that needs approval is denied at once (no hang), and the worker reports it as `STATUS: blocked`.
- Resume after the user answers: the same command with `--resume <session_id>` (from the previous result file) right after `-p`, and the next `<n>`.

Then wait and judge the run exactly as with the hook: `run-result.py <topic> --wait` (skill repo-plan).

# Claude Code Dev Flow

一套 `~/.claude` 設定，把 Claude Code 變成測試先行的小型開發團隊。

寫程式的 agent 放任不管時，可能跳過測試、自己給自己打分數、慢慢偏離計畫。這套設定把工作拆成規劃（和你一起）與開發（背景 worker 加上各司其職的 subagent），並用 hook 而不是提示詞來強制規則，agent 沒辦法說服自己繞過去。

[English](README.md)

## 快速開始

[安裝](#安裝)之後，在你自己的終端機、任何 git repository 之外：

```bash
bash ~/.claude/templates/new-repo.sh my-app --lang python
```

接著在 `my-app-Workforest/my-app/` 開啟 Claude Code，然後：

1. 輸入 `/repo-plan`，和 Claude 談到第一件事的計畫定案。
2. 輸入 `wt queue <topic>` 開始開發。
3. 用 `wt status` 看進度。所有檢查都通過時，成果會合併進你的本地 `main`。

## 功能

- **你規劃，worker 開發。** 計畫在一般 session 裡談定；背景 worker 在自己的 git worktree 裡開發，你的 checkout 不受影響。
- **測試先行。** 測試規劃、規格審查、QA、開發，以及看不到計畫的 code reviewer，各做一件事。
- **規則是強制的，不是請求。** hook 擋下越權的修改，檢查函式大小、複雜度、覆蓋率和 mutation 結果，並停掉超支的執行。
- **用真實資料檢查。** 完成的 branch 在合併前可以經過腳本檢查和獨立的 verifier agent。
- **免看管的合併。** 本地模式下，完成的工作自動合併並收尾；佇列中的工作依序開始。
- **Worker pane。** 側邊面板顯示每個 worker 的進度和花費，附啟動、續跑、停止按鈕。

## 需求

- Linux 或 WSL2
- [Claude Code](https://docs.claude.com/en/docs/claude-code)，已登入，並支援 auto 權限模式、sandbox 和外掛目錄（內附的 `settings.json` 三者都用到）
- Python 3 與 [uv](https://docs.astral.sh/uv/)
- git
- bubblewrap（`bwrap`），用來在沒有網路的環境跑 quality gate
- 選用：有 cgroup v2 的 systemd 使用者 session（gate 的資源限制）、Go 工具鏈（Go repository 用）

## 安裝

1. 備份你現有的 `~/.claude`，然後把這個 repository clone 成 `~/.claude`。
2. 打開 `~/.claude/settings.json`，改掉和你機器有關的部分：sandbox 路徑（`/mnt` 和 `/run/WSL` 只有 WSL2 才有，`/run/user/<uid>` 要換成你的 user id）、允許的網路網域、`model` 和 `permissions.defaultMode`。
3. 把你自己的設定值寫進 `~/.claude/config/local.json`，個人規則（例如回覆語言）寫成 `~/.claude/rules/` 底下的檔案。兩者都不進 git。
4. 檢查結果：

   ```bash
   python3 ~/.claude/config/homeconfig.py check
   ```

## 使用方式

在 Claude Code 提示裡輸入這些。`/repo-plan` 會開啟一段對話；`wt` 指令由 hook 回應，不消耗模型回合。

| 你輸入 | 發生什麼事 |
|---|---|
| `/repo-plan` | 你和 Claude 談定計畫；Claude 為它開一個 worktree |
| `wt queue <topic>` | worker 開始；有別的在跑就排隊等 |
| `wt status` | 顯示每一輪正在做什麼 |
| `wt resume <topic>` | 讓停下來問你事情的 worker 繼續 |
| `wt merge <topic>` | 核准被檢查擋下的合併 |

另外還有：`wt launch`、`wt stop`、`wt wrapup`、`wt reconcile`，以及 PR 模式用的 `/finish-worktree` 和 `/pr-conflict`。worker pane 外掛再加上 `wt pane`（開面板）、`wt auto`（規劃完自動啟動 worker）和 `wt local`（切換模式）。

**本地模式與 PR 模式。** 本地模式下，完成的 branch 在所有檢查通過時合併進本地 `main`。PR 模式下由你自己 push 並開 pull request。`new-repo.sh` 建立的 repository 一開始是本地模式；其他 checkout 在你執行 `wt local on` 之前是 PR 模式。

## 運作方式

```
/repo-plan  ->  worker in its own worktree  ->  checks  ->  merge
 (you)          qa-planner, spec-reviewer,      gates,      (local main)
                qa, developer, code-reviewer    verifier
```

規劃 session 寫出計畫、估算和真實資料檢查。worker 照計畫一步一步做；hook 在每次交回和 commit 時跑 quality gate，預算機制會停掉超支的執行。需要人決定時，worker 會停下來通知你。合併條件列在 `hooks/worker/auto-merge.py`。

quality gate 涵蓋函式大小、複雜度對覆蓋率，以及 mutation 結果。Python 和 Go 開箱即用。TypeScript 檔會自動套用大小檢查；它的覆蓋率與 mutation gate 需要 repository 在 `.claude/quality-gates.json` 列出 `typescript` 並自備指令。機器支援時，gate 指令還會在 CPU 與記憶體限制下執行（`cgroup_guard`）。

每個 skill 和 agent 的職責寫在 `skills/` 與 `agents/` 底下各自的檔案；整個系統的設計在 [ARCHITECTURE.md](ARCHITECTURE.md)；修改 hook 的慣例在 [hooks/RULES.md](hooks/RULES.md)。

## 設定

- `config/home.json` 放每個預設值，每個鍵旁邊都有說明。
- `config/local.json` 放你的覆寫；不合法的值退回預設並警告。
- repository 可以設 `.claude/quality-gates.json`（測試、覆蓋率、lint 指令）、`.claude/flow.json`（佇列上限）和 `.claude/guard-paths.json`（哪些路徑算測試）。

例如，給預算更多餘裕：

```json
{ "budget": { "budget_headroom_factor": 1.5 } }
```

讀取單一生效值：`python3 ~/.claude/config/homeconfig.py get <section> <key>`。

公開版不含測試，也不含公開檢查與 rehearsal 工具：`hooks/tests/`、mod 測試、`hooks/tools/public-check.py`、`hooks/tools/rehearse.py` 不在匯出範圍內（not included in the public version；`config/home.json` 的 `public_check_verification_only`）。

## 疑難排解

| 症狀 | 解法 |
|---|---|
| `wt ...` 沒反應 | hook 沒註冊；檢查 `settings.json` 的 `UserPromptSubmit`。`wt pane`、`wt auto`、`wt local` 則檢查 `CLAUDE_CODE_PLUGIN_DIRS` |
| gate 顯示 `bwrap unavailable` | 執行 `bwrap --ro-bind / / --unshare-net true` 查看原因 |
| worker 連不到某個網域 | 把網域加進 repository 的 `.claude/settings.json` sandbox 允許清單，再 `wt resume` |
| worker 找不到工具 | 在 `config/local.json` 的 `toolchains.tools` 設定工具路徑 |
| 改了 `quality-gates.json` 沒效果 | gate 從整合 branch 讀取，先合併 |

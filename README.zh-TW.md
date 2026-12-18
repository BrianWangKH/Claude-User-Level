# Claude Code 開發框架

這棵檔案樹包含 Claude Code home runtime 與開發工具。安裝後，檔案位於 home 根目錄；文件與設定使用相對於 home 根目錄的路徑。Public release 使用相同的安裝檔案樹，並排除設定指定的驗證專用與私有資料路徑。LangGraph driver 會在各自的 Git worktree 執行規劃好的 topic flow；hook 負責事件處理、政策 guard、狀態記錄，以及 `wt` 指令橋接。對話 skill 支援使用者與 Claude 一起規劃及直接開發。

[English](README.md)

## 快速開始

完成[安裝](#安裝)後，在主 checkout 開啟 Claude Code。用 `/repo-plan` 討論計畫，將定案內容存入 `plans/topics/<topic>.md`，並寫入分支名稱，例如 `Branch: fix/api/<topic>`。在同一個對話執行下列指令。

```text
wt launch <topic>
```

`fix/` 分支使用 minor-fix，`feature/` 分支使用 feature-flow。driver 會依照計畫建立 branch 和 worktree。使用 `wt status`、`wt resume <topic>` 和 `wt stop <topic>` 管理執行。`wt queue <topic>` 會在本地模式排入 topic；`wt queue` 顯示佇列並啟動符合條件的執行。若本地合併被暫停，可用 `wt merge <topic>` 核准。

## 各部分的職責

- **對話 skill** 支援互動式規劃與直接開發。
- **LangGraph flow** 負責 topic 的完整生命週期與角色順序。minor-fix flow 和 feature-flow blueprint 會執行 QA、開發、審查及設定的 gate，並使用有界的修正與決策路徑。
- **Hook** 執行事件層級的 guard、記錄狀態和報告，並把輸入的 `wt` 指令交給 driver；hook 不負責編排 topic flow。
- **Gate** 在設定的程序與 sandbox 限制下執行靜態分析、覆蓋率、mutation 和安全檢查等工作。

本地模式會在 driver 記錄的檢查與合併條件通過後進行合併；PR 模式則由使用者負責整合。

系統元件、狀態與信任界線請見 [ARCHITECTURE.md](ARCHITECTURE.md)；現役 hook 契約請見 [hooks/RULES.md](hooks/RULES.md)。

## 需求

- Linux 或 WSL2，核心須支援 Landlock ABI 3 以上版本及使用者命名空間
- 使用內建角色介面和互動指令時，請安裝 [Claude Code](https://docs.claude.com/en/docs/claude-code) 並登入。單獨安裝框架可略過此步。若要接入其他 CLI，需實作對應的參數與回應轉換，詳見[角色介面](ARCHITECTURE.md#driver-and-role-nodes)。
- Python 3、[uv](https://docs.astral.sh/uv/)、Git 與包含 Cargo 的 Rust 工具鏈
- bubblewrap（`bwrap`），供 quality gate 使用 sandbox
- 選用：systemd 使用者 session 與 cgroup v2（限制 gate 資源）；Go 專案和自動安裝 Go 掃描引擎需要 Go 工具鏈

## 安裝

1. 備份現有的 `~/.claude`，再把這個 repository clone 成 `~/.claude`。
2. 執行 `bash ~/.claude/install.sh`，啟用根目錄的 ignore 檔並檢查必要工具。預設只列出缺少的項目。首次安裝須在本機編譯執行檔。
3. 檢查 `~/.claude/settings.json` 中與機器有關的 sandbox 路徑、允許的網域、model 和權限模式。
4. 將機器專用覆寫放在 `~/.claude/config/local.json`，個人指示放在 `~/.claude/rules/`。本機設定不會由 Git 追蹤。
5. 在可連網的環境執行 `bash ~/.claude/install.sh --install`。安裝程式會使用 Python 的 venv 與 pip 下載離線工作階段所需的 wheel 套件檔、補齊 uv 快取、取得 Cargo 鎖定的依賴並編譯缺少的 Rust 工具。缺少掃描引擎時，會透過 Go 安裝 Gitleaks 和 OSV-Scanner，透過 uv 安裝 Semgrep Community Edition 和 GuardDog，透過 Cargo 安裝 cargo-audit。已安裝的執行檔和自訂引擎位置維持原狀。安裝程式不會執行 sudo。
6. 依照提示補齊其餘必要項目。更新原始碼後，執行 `python3 ~/.claude/hooks/tools/build-gates.py` 重新編譯。
7. 驗證安裝與設定：

   ```bash
   bash ~/.claude/install.sh
   python3 ~/.claude/config/homeconfig.py check
   ```

## 設定

- `config/home.json` 放 runtime 預設值；`config/local.json` 放機器專用覆寫。
- `config/registry/` 登錄狀態種類、事件、環境變數與規則詞彙。
- Repository 可在自己的 `.claude/` 目錄提供 quality gate 指令和專案設定；這些設定在該 repository 的脈絡中讀取。

用 `python3 ~/.claude/config/homeconfig.py get <section> <key>` 讀取 home 設定的生效值。

## 疑難排解

| 症狀 | 檢查方式 |
|---|---|
| `wt` 指令沒有被處理 | 確認 `settings.json` 有註冊 hook；若是特定執行失敗，查看 driver 狀態。 |
| Gate 無法啟動 | 確認已安裝 `bwrap`，且設定的 gate 工具鏈可用。 |
| 角色無法連線到某網域 | 檢查 repository sandbox 的允許網域設定。 |
| 角色找不到工具 | 在 `config/local.json` 的對應 toolchain 設定工具路徑。 |

# Claude-User-Level

**讓 AI 自主開發，讓你在合併前看見每項改動的驗證依據。**

作者與維護者 [BrianWangKH](https://github.com/BrianWangKH) · [MIT License](LICENSE)

定好需求後，讓多個任務各自推進。回來時，你可以查看哪些決定還需要你拍板、回歸測試是否抓到原本的錯誤，以及即將合併的版本是否經過審查。

Claude-User-Level 在獨立的 Git worktree 中執行任務。為了把有限的推論預算用在工程判斷上，LangGraph Driver 負責執行檢查、記錄進度、分派返工和控制合併。預設使用 Claude Code，也可以透過 [OpenCode](docs/customization.md#route-qa-and-development-through-opencode-v2) 將 QA 與開發工作交給本地模型。

[English](README.md) · [第一個任務](docs/getting-started.md) · [架構](ARCHITECTURE.md) · [設計演進](docs/evolution.md)

以下連結的手冊以英文撰寫。

```mermaid
flowchart TD
    Plan["定案的計畫"] --> Topic["在獨立 worktree 啟動任務"]
    Topic --> Split["Fix 或 Feature · QA 與 Developer 分工"]
    Topic --> Planner["Planned Fix · Spec Planner"] --> Split
    Topic --> Worker["Hot Fix · 單一 Worker"]
    Split --> Checks["安全 · 靜態分析 · 測試套件 · CRAP"]
    Worker --> Checks
    Checks --> Review["Mutation 與獨立審查"]
    Review -->|需要修正| Repair["交還對應角色"]
    Repair --> Checks
    Review -->|接受| Finish["驗證與整合"]
    Finish --> Local["本機合併或等待核准"]
    Finish --> PR["交由使用者處理 PR"]
```

上圖呈現共通階段。[流程詳解](docs/workflows.md)另有測試提交、盲審和目標分支變動後的重新檢查。

## 如何選擇流程

| 你已經知道什麼 | 分支範例 | 執行方式 |
|---|---|---|
| 缺陷和修正方向都明確 | `fix/api/empty-response` | QA 寫回歸測試，Developer 修正程式。Driver 將測試與實作分開提交。 |
| 修正目標明確，涉及多個案例 | `plannedfix/api/empty-response` | Spec Planner 整理測試案例和必須維持的行為，再由 QA 與 Developer 分工。Reviewer 對照原始需求審查。 |
| 能重現症狀，還要調查原因 | `hotfix/api/empty-response` | 一位 Opus Worker 在同一份上下文裡調查、寫測試和修正，之後仍有獨立審查。 |
| 需要新的行為 | `feature/api/empty-response` | 先規劃及審查測試計畫。實作後，Reviewer 在看不到計畫的情況下反推程式行為，Verifier 再與你核准的需求比對。 |
| 一個目標需要多次可獨立審查的改動 | `epic/reports` | [Epic](ARCHITECTURE.md#run-a-local-epic) 依序執行 Feature，逐次合併到本機 Epic 分支。你驗收整體成果後，再決定如何整合到主分支。 |

上圖是單一任務的流程。Epic 由終端機啟動，使用獨立的[父圖與驗收流程](docs/workflows.md#when-to-use-an-epic)。

Hot Fix 以較高的模型成本減少交接次數。它保留 Mutation 與獨立審查，但**不會自動執行 Red Check**。審查時請確認有證據顯示新測試在原始程式上會失敗。

## 試跑一次

[安裝](#安裝)後，在**要修改的專案主 checkout** 開啟 Claude Code。初次使用建議選擇可拋棄的專案或分支，先確認整合模式。Local 模式可能自動合併，PR 模式由你完成整合。

Driver 預設以 Python 執行覆蓋率、Mutation 和適用的 Red Check。使用其他語言前，請先[檢查語言設定](docs/customization.md#check-the-driver-language)。

在 Claude Code 對話框輸入 `/repo-plan`。以下是虛構的 HTTP client 教學範例，請依自己的專案調整。

> 204 回應沒有內容，現在 client 卻會嘗試解析 JSON。請讓 204 回傳空結果，保留 200 回應遇到格式錯誤時的報錯行為，並補上回歸測試。Topic 用 empty-response，分支用 fix/api/empty-response。

閱讀 `plans/topics/empty-response.md`。確認專案已就緒、計畫已定案後，在 Claude Code 逐一輸入以下指令。

```text
wt launch empty-response
wt status empty-response
```

Driver 會建立 worktree。透過狀態查詢或選用的 wt 面板，就能看到目前節點及等待你決定的事項。[設定專案](docs/getting-started.md) · [停止、續跑與核准合併](docs/operations.md)

## 什麼條件下可以合併？

- **驗證測試本身。** 適用 Red Check 時，在尚未修正的程式上執行新案例。匯入失敗不能證明測試抓到了缺陷。
- **評估覆蓋率背後的意義。** 將函式複雜度和覆蓋率一起考慮，再透過 Mutation 檢查測試能否辨識行為變化。[品質檢查](docs/quality.md)
- **保護定案內容。** 比對計畫指紋，檢查角色的實際修改是否符合其職責範圍。[信任邊界](docs/security.md)
- **核對需求。** Feature 的審查者看不到計畫，必須從改動反推程式行為。Verifier 再把這份描述與定案需求比對，找出落差。
- **核對版本。** 審查與測試證據必須適用於要整合的版本。合併結果改變後可能需要重新驗證。

## 同時處理多個任務

wt 面板會把執行中的圖和待辦、排隊中的任務分開顯示。選定任務後，需要確認的按鈕預設在五秒內再按一次才會執行。兩個任務可以同時開發，在本機整合時則輪流處理。[了解兩種佇列](docs/operations.md#why-a-ready-topic-can-still-be-waiting)。

每套平行測試都可能啟動多個測試行程。[共用資源登記表](docs/testing-the-harness.md#share-capacity-across-worktrees)會計入其他套件已預約的資源。因此即使在不同 worktree，第二套測試也可能分到較少的行程。

## 讓下一次開發更順利

從[執行報告](ARCHITECTURE.md#inspect-a-run-after-cleanup)查看哪些檢查擋下了改動、哪些工作需要返工，以及流程在哪裡等你決定。執行 Epic 時，也可以對照各個 Feature 與整體結果。

若三位 Agent 都花時間尋找同一份測試資料，就把位置記在下一位 QA 會讀到的地方。將專案知識放入[角色筆記](docs/customization.md)，讓[通用工程方法](docs/philosophy.md)能跨專案重用。互動式收尾時，除了檢視交付成果，也回顧成本和過程中耗費時間的環節。

## 需求

- Linux 或 WSL2，核心須支援 Landlock ABI 3 以上版本及使用者命名空間
- 使用內建角色介面和互動指令時，請安裝 [Claude Code](https://docs.claude.com/en/docs/claude-code) 並登入。單獨安裝框架可略過此步。若要接入其他 CLI，需實作對應的參數與回應轉換，詳見[角色介面](ARCHITECTURE.md#driver-and-role-nodes)。
- Python 3.12 以上、[uv](https://docs.astral.sh/uv/)、Git 與包含 Cargo 的 Rust 工具鏈
- bubblewrap（`bwrap`）0.8.0 以上、非 setuid，供 quality gate 使用 sandbox
- 選用：systemd 使用者 session 與 cgroup v2（限制 gate 資源）；Go 專案和自動安裝 Go 掃描引擎需要 Go 工具鏈

## 安裝

1. 備份現有的 `~/.claude`，再把這個 repository clone 成 `~/.claude`。
2. 執行 `bash ~/.claude/install.sh`，啟用根目錄的 ignore 檔並檢查必要工具。預設只列出缺少的項目。首次安裝須在本機編譯執行檔。
3. 檢查 `~/.claude/settings.json` 中與機器有關的 sandbox 路徑、允許的網域、model、effort（`effortLevel`、`maxEffortLevel`）和權限模式（`permissions.defaultMode`、`permissions.denyInsteadOfPrompting`）。
4. 將機器專用覆寫放在 `~/.claude/config/local.json`，個人指示放在 `~/.claude/rules/`。本機設定（公開版不含）不會由 Git 追蹤。
5. 在可連網的環境執行 `bash ~/.claude/install.sh --install`。安裝程式會使用 Python 的 venv 與 pip 下載離線工作階段所需的 wheel 套件檔、補齊 uv 快取、取得 Cargo 鎖定的依賴並編譯缺少的 Rust 工具。缺少掃描引擎時，會透過 Go 安裝 Gitleaks 和 OSV-Scanner，透過 uv 安裝 Semgrep Community Edition 和 GuardDog，透過 Cargo 安裝 cargo-audit。已安裝的執行檔和自訂引擎位置維持原狀。安裝程式不會執行 sudo。
6. 依照提示補齊其餘必要項目。更新原始碼後，執行 `python3 ~/.claude/hooks/tools/build-gates.py` 重新編譯。
7. 驗證安裝與設定：

   ```bash
   bash ~/.claude/install.sh
   python3 ~/.claude/config/homeconfig.py check
   ```

## 設定

- `config/home.json` 放 runtime 預設值；`config/local.json`（公開版不含）放機器專用覆寫。
- `config/registry/` 登錄狀態種類、事件、環境變數與規則詞彙。
- Repository 可在自己的 `.claude/` 目錄提供 quality gate 指令和專案設定；這些設定在該 repository 的脈絡中讀取。

用 `python3 ~/.claude/config/homeconfig.py get <section> <key>` 讀取 home 設定的生效值。

## 疑難排解

| 症狀 | 檢查方式 |
|---|---|
| `wt` 指令沒有被處理 | 確認 `settings.json` 有註冊 hook；若是特定執行失敗，查看 driver 狀態。 |
| Gate 無法啟動 | 確認已安裝 `bwrap`，且設定的 gate 工具鏈可用。 |
| 角色無法連線到某網域 | 檢查 repository sandbox 的允許網域設定。 |
| 角色找不到工具 | 在 `config/local.json`（公開版不含）的對應 toolchain 設定工具路徑。 |

## 延伸閱讀

- [設計原則](docs/philosophy.md)與[專案客製化](docs/customization.md)
- [如何驗證框架](docs/validation.md)與[如何控制測試成本](docs/testing-the-harness.md)
- [架構與原始碼索引](ARCHITECTURE.md)與[Hook 開發規範](hooks/RULES.md)

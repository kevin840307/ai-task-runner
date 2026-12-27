# 測試矩陣

這份文件區分 deterministic CI 已覆蓋項目，以及仍必須用 real backend / soak 實跑的項目。

## Deterministic CI

一般 GitHub gate 會跑 Ubuntu + Windows compile/pytest，以及 React Studio build。CI 也會重新建置 Workflow Editor，並驗證已提交的 `ui/static/workflow-studio-app` 與 `ui/studio-src` 完全一致；CI 只做 verify，不會自行改寫 branch。

| 區域 | 覆蓋 |
| --- | --- |
| Workflow schema | Stage type/options、AI Stage profile、未知欄位拒絕、只允許 PASS/FAIL route、target 存在性、dynamic producer child Stage 驗證 |
| Semantic routing | PASS next、顯式 PASS/FAIL、done/stop、backward loop、未 routing FAIL 安全停止 |
| Technical ERROR | Stage/global retry、無限 `-1`、Same Session retry、Fresh Session rotation、partial-write recovery、Review finite-retry fail-soft Skip、非 Review finite exhaustion fail-closed、KeyboardInterrupt/SystemExit 不被吞掉 |
| Session policy | main/role/fresh、非法 mode、role durable restore/persist、fresh 不持久化、單一 role reset、global reset、錯誤後 session rotation |
| Dynamic child Workflow | producer-defined tasks/stages、Plan Execute→Review 展開、nested producer 隔離、child 跑完才回 parent、Resume 不重跑 producer |
| Dynamic Handoff | target allow-list、非法 target、一次只選一個 target、role -> coordinator、final validator FAIL -> coordinator、durable resume |
| Prompt | Dynamic shared worker 會 render role `instructions`；prompt category ownership；共用 retry/continue/recover control envelope |
| Validator | File command validator、AI validator、多 validator 任意位置、多次 AI vote、validator FAIL rollback |
| 動態 Producer | Plan producer-defined Execute/Review children、自訂/plugin `produces: tasks|stages`、nested dynamic expansion |
| Resume/state | workflow position、durable expanded Workflow、dynamic task groups、transition_previous、role Sessions、損壞 state 拒絕 |
| Dry Run | 正常 closure、FAIL loop、Dynamic Handoff、自訂 dynamic producer、non-converging cutoff、非法 schema/route |
| Stage Probe | 隔離 Real Stage 真實 backend 呼叫、固定 Prompt Agent Ping、bounded test retry safety、回傳 result/next target 且不繼續 workflow |
| Studio backend | YAML graph save/validate、Save 前完整 flow/routes/targets/schema 驗證、Stage CRUD、asset root、prompt reference、Stage test sandbox |
| Studio React | PASS/FAIL/Handoff handle 可自由連接/刪除/retarget、刪除 PASS 不會暗走 next、Palette 搜尋、安全 Duplicate、Review max_failures UI、Dynamic branch layout、session-policy UI 防呆、沒有 ERROR edge、Workflows/Prompts 分離導覽、Prompts/Workflows 的 Project 點擊皆回 Tasks/Chat、Designer 實際拉 edge → 儲存 YAML → production loader + FlowEngine dry-run 走同一條 edge、Interface settings 不佔主導覽、Stage Form/YAML/Routing/Test ownership、常見桌面解析度 overflow 檢查 |
| Process/runtime | ownership/orphan/supervisor/control-file probes、同 checkpoint 重複 crash 持續 restart、capped process backoff |

## 負向 / 已移除契約

測試必須拒絕或證明不存在：

- `routes.error`；
- repair/recover/restart_at/repeat/max_attempts/on_exhausted graph control；
- 不存在 Discussion / Group Chat runtime 或 UI mode；
- 已刪 compatibility runtime module；
- 舊 Workflow/Prompt asset path。

## Tool Workflow Preflight

`tool/workflow/` 代表性 YAML 必須能被 production loader 載入，並相容 `tool/workflow_dryrun.py`。目前範例只使用 Review gate、Validator 與 custom task production，不存在 Grill runtime 契約。

## real-Qwen 短 gate

real backend proof 使用：

```powershell
tool\qwen_live_reliability_0_5h.bat
```

在 soak 前會先跑 deterministic preflight，再跑 real-Qwen：

- file / AI / mixed topology；
- Dynamic Handoff target 選擇；
- main / reusable role / fresh session policy；
- 同一 role 被再次選中時必須沿用相同 Session；
- Review FAIL rollback 與 durable `max_failures` 第四次進入 bypass/reset；
- Validator FAIL rollback；
- HTTP 429 / 502 / 503；
- raw disconnect；
- expired Session -> Fresh Session；
- process restart / detached UI resume；
- YAML List resume；
- custom Stage / custom dynamic producer；
- protected-file policy；
- Runner + Worktree + snapshot + FIFO MergeQueue + MergeManager；
- 同專案 concurrent Main Task 的真實 Git conflict 與 Recovery Runner；
- 多 Project 同時各跑多 Task，確認 repository-scoped queue/lock 不互相污染；
- timeout/recovery budget；
- final AI voting。

為了在修正單一 live failure 後快速重測，可先列出穩定的 probe 序號/名稱，再從指定步驟開始，不必每次重跑前面全部 probe：

```powershell
tool\qwen_live_reliability_24h.bat --list-probes
# 先在清單找到 review-failure-routing 等 probe 對應的 1-based 序號，
# --start-probe 只接受該數字，不接受名稱。
tool\qwen_live_reliability_24h.bat --start-probe 29
```

`--start-probe` 只略過指定步驟之前的 probes；後續 probes 與原本要求的 soak 仍會繼續。partial-run summary 會記錄起始 probe，且不會把被 skip 的 probes 誤標為 PASS。

「script 有 probe」不代表「probe 已 PASS」。要宣稱 live reliability 必須保留該次 run directory / summary。

將 `QWEN_HOME` 指向含本機模型 `settings.json` 的專用測試設定目錄，即可隔離 live run 與日常 Qwen 設定。測試工具會暫時改寫所選設定的端點，結束後再還原。

在 Windows 上，長測會保留啟動器的主視窗，子程序在背景執行。子程序輸出仍可從執行紀錄查看。

執行 `python tool/qwen_live_reliability.py --list-probes` 可查詢 `parallel-files-delivery`。每組案例會在同一專案並行執行兩個 Worktree 任務，分別測試不同檔案的泡沫排序與 Hello World、在同一個 Python 檔案新增不同函式，以及修改同一個函式。同檔案案例必須實際發生 Git 衝突，並從最新目標版本修復。合併前會驗證整合後的行為，長測也會定期重跑這些案例。

## 24H 驗收

短 live gate PASS 後再跑：

```powershell
tool\qwen_live_reliability_24h.bat
```

24 小時批次檔會先跑 Runner、Git 交付、Chat 和無視窗瀏覽器回歸測試。執行前需安裝 CI 測試依賴與 Playwright Chromium。瀏覽器檢查涵蓋問答、工具活動、建立任務、Tasks 看板、結果與紀錄，以及窄視窗的 Workflow 設定。前置測試紀錄存於執行目錄的 `regression-preflight.log`。

在原生 Windows 上執行且不使用 Docker 時，加上 `--soak-sandbox-every 0`。24 小時驗收仍須通過 API 重試、逾時、任務清單重啟、AI 驗證，以及並行 Worktree 交付。

24H 必須有完整 wall-clock evidence，並確認：

- ownership lock 不會卡死；
- stop/crash/resume 後沒有 orphan process；
- state/log 不會無限成長；
- committed workflow/task position 不遺失；
- role Session 不損壞；
- resume 時 frozen Workflow/Prompt resource 穩定；
- 24H soak 第 1 輪一定跑 multi-Project stress，之後每 2 輪重跑一次 concurrent Task/worktree/merge/recovery；
- `summary.json` 的 `soak_multi_project_runs`、`soak_multi_project_projects`、`soak_multi_project_tasks`、`soak_multi_project_recoveries` 必須持續累積；
- 每次 multi-Project stress 完成後清除暫存 Project，且最終 `active_process_markers == 0`；
- conflict recovery 必須從最新 target HEAD 建立，不能覆蓋先前已合併 Task。

Deterministic CI、短 live gate、24H soak 是三個不同的信心層級。24H PASS 是 24×7 運行的高信心證據，但不是對未來所有故障的數學保證。

- Workflow Library 右鍵 Chat 顯示切換（顯示/隱藏）與 Chat picker 即時過濾。
- 沒有有效已保存 Workflow 偏好時，Chat 預設選擇 `ralphy_ai_validate.yaml`。
- 主導覽分離 Workflows / Prompts，不額外顯示重複的 Settings nav。
- Stage Editor 契約為 `Form | YAML | Routing | Test`，Stage YAML 共用既有 source parser。
- 桌面 browser layout/context-menu smoke：1024、1280、1366、1440、1920 寬度。


## Browser CI source 一致性

Ubuntu Playwright/Chromium job 會先 build 當前 `ui/studio-src`，再執行 browser E2E，
避免拿 stale committed bundle 測最新 source。`AI_TASK_RUNNER_BROWSER_REQUIRED=1`
會強制 browser tests 真正執行，沒有 Chromium 時直接 FAIL，不允許默默 skip。

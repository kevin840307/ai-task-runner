# Project Chat API 契約

Project Chat 是一般對話介面。它共用既有 UI server 與 Agent adapter boundary，但不執行 Runner workflow，也不擁有 Runner runtime state。

## Ownership

```text
Project Chat UI
  -> UIServer
     -> ChatService          持久化 Session/Message/Queue/Ask/Event
     -> ChatAgentService     單一普通 Agent turn + cancel
     -> Agent capability/settings services
     -> TaskDraftService     暫存 TaskDraft generation

明確 Task Create / Run
  -> Task service / Runner public boundary
```

一般 Chat 交給所選 Agent。明確輸入 `@task <需求>`、`@task-list <需求>` 或「請建立任務：需求」會產生草稿。若同時授權執行，可在指令加上 `--run`，或輸入「請建立並執行任務清單：需求」。這會驗證草稿、建立任務並入列。意思不明時由 Agent 先詢問。

可選取 Agent Skill，或直接輸入其原生斜線指令。Chat 會將指令與參數送到所選 Agent Session。Qwen 的 `/goal <條件>` 在 Chat 執行原生目標，`/goal` 查詢狀態，`/goal clear` 清除目標。Chat 會即時接收公開回覆，並保存原生目標的結果，包含 Agent 無法繼續時的暫停狀態。`@goal` 會交給所選 Agent。Qwen 將它視為原生 `/goal` 的別名。

## Durable identity 與 state

Chat session、message、turn、Queue item、Ask request、TaskDraft 都使用 Backend 產生的穩定 ID。可重試的 mutation 使用 `request_id`，避免 HTTP retry 無聲建立重複 durable work。

Chat state 依 Project 儲存在 `.ai-task-runner/ui/chat/`。Message history 與 Runner Task history 分開。

未命名的 Chat 會以第一則已儲存的使用者訊息作為標題。手動指定的名稱優先。

## 主要 HTTP surfaces

| 能力 | Surface |
| --- | --- |
| Session list/create/select/rename/delete | `/api/chat/sessions`, `/api/chat/session/*` |
| Message history | `/api/chat/messages` |
| 普通 Agent turn / cancel | `/api/chat/turn`, `/api/chat/turn/cancel` |
| Queue/status | `/api/chat/queue`, `/api/chat/queue/*` |
| 讀取或取消等待中的提問 | `/api/chat/ask`, `/api/chat/ask/cancel` |
| Durable event cursor | `/api/chat/events` |
| TaskDraft generate/update/dismiss | `/api/chat/task-draft*` |
| TaskDraft validate/create | `/api/tasks/validate-draft`、`/api/tasks/create-from-draft` |
| 明確 Quick Goal 建立 + 執行 | `/api/tasks/goal` |
| Workspace 選項 projection | `/api/tasks/workspace-options` |
| Task Workspace result / direct merge / explicit Publish / cleanup | `/api/tasks`、`/api/tasks/merge`、`/api/tasks/publish`、`/api/tasks/cleanup` |
| Project Agent/Model/Mode/Reasoning/Workflow | Project preferences + backend capability/catalog APIs |

專案執行設定沿用目前的全域預設，直到專案儲存自訂值。偏好設定回應會標示每個欄位的來源，分別為 `global`、`project` 或 `agent`。選擇的 Agent 或模型與全域值不相容時，相關設定採用 Agent 預設。提交 `inherit_defaults: true` 會清除專案執行設定的自訂值，並保留驗證器設定。

Event feed 採 bounded durable polling，因為現有 UI 已擁有 non-overlapping polling。這不會建立第二套 SSE/WebSocket connection manager，而且 Chat event 與 Runner runtime event 保持分離。

Qwen 對話執行時，Queue 狀態可包含有長度上限的公開回覆預覽與目前工具類別。預覽只屬於當前回合，回合結束即清除。最終回覆仍由既有的訊息流程保存。

Queue 順序刻意由 service 擁有並維持 FIFO。公開操作只有 Edit/Delete；產品契約不允許使用者排序，因此不提供 reorder endpoint。Merge preflight/status 透過 canonical Task Workspace result 與 `/api/tasks/merge` 回傳；Merge Chat 也直接用同一份 Task result 組 handoff prompt，不建立重複的 merge-context API。Publish 是獨立且明確的結果動作，正常 Task lifecycle 永遠不會自動呼叫。Workspace cleanup 同樣是獨立 explicit action：Reset/Rerun 只 archive 並保留 Run history；Cleanup 只移除通過 ownership 驗證的 Task/Recovery worktree 與 local branch，同時保留 Task history；暫停或完成的任務可以一次確認刪除。刪除會先清理通過 ownership 驗證的 Task／Recovery 工作樹和本機分支。清理失敗時會保留任務紀錄供重試，目標分支與專案檔案維持原樣。Task Editor 不複製 Workspace policy；`/api/tasks/workspace-options` 直接由 canonical Backend resolver 投影 Auto/Main/Isolated 的可用性，包含目前 Main 是否忙碌與 Global concurrent-Main 設定。

互動提問會結束 Agent 回合，並以含選項的助理訊息保存在對話紀錄。選擇單選或多選答案並送出時，會以 `ask_id` 與 `answers` 呼叫 `/api/chat/turn`，開啟一般的使用者回合。等待提問時也可直接在輸入框傳送新訊息。Chat 閒置時可以回到表單再次送出。「分析與工具」會保留在各自的回覆。

使用者明確請 Agent 提問時，Chat 也能把 Agent 的一般文字回覆顯示為可操作的表單。Agent 以 Markdown 清單列出的選項，或以「或」連接的兩個粗體選項，都會保留。

表單開啟回合時，Agent 會一併收到原問題和使用者選擇的答案，對話紀錄顯示使用者的答案。該次回覆停用互動提問，避免已回答的問題再次彈出表單。

Chat 在準備任務草稿時會顯示進度提示。「建立並執行」會將任務加入佇列，並在開啟的 Chat 留下狀態卡。「建立任務」會先儲存任務，供稍後執行。重新整理後仍可在 Tasks 查看任務與執行紀錄。

Chat 生成草稿時會鎖定輸入框，仍可停止。格式錯誤時會在同一 Agent 工作階段修正最多兩次，並可在原本時限內用新工作階段再試一次。草稿仍須通過驗證才能建立。Chat 頁首的 Tasks 按鈕可開啟右側抽屜，查看目前及近期完成的任務。抽屜會標示合併阻擋原因，並在適用時提供停止與重試。手動合併遇到目標變更時會等待，目標恢復乾淨後自動續跑。

等待合併會顯示目前隊首任務。服務會檢查隊首所屬專案的任務紀錄，舊項目則檢查已登記專案。確認任務已遺失、仍是同一筆隊首，且沒有進行中的合併交易或目標 Git 操作後，會自動解除。下一筆任務會繼續檢查合併條件，原有工作樹及分支會保留。Chat 任務抽屜也可透過 `/api/tasks/merge/release-missing-head` 請求同一項檢查。

合併技術錯誤會自動重試，間隔從 5 秒開始，最多增加到 60 秒。下次重試時間會隨任務保存，重新開啟 Runner 後會接續同一筆合併。技術錯誤不占用衝突修復次數。

任務清單的目前項目若有變更只保留在 Worktree，清單會等待。保留的成果合併到目標分支後，該項才計入完成，Runner 再自動啟動下一項。沒有變更的項目，或直接寫入專案資料夾的本機項目，可在執行完成後接續。

Main 與 Worktree 任務進入合併流程後皆支援自動修復衝突。Runner 以目標分支最新提交建立隔離的修復工作樹，提供任務差異並執行原任務的 Workflow，之後自動重試合併。合併失敗次數上限依設定決定，超過上限時會保留結果供檢查。若任務的 Supervisor 非正常退出，Task 服務會在原 worker 結束後接續已保存的執行。使用者明確停止的任務會維持暫停。

## Cancel、reconnect、restart

- Turn cancel 對目前 active turn 是 idempotent，也會取消 waiting Ask。停止串流回合後，已收到的公開回覆預覽會保存在對話紀錄中。
- Agent subprocess timeout 有上限；cancel 會沿 canonical backend process runner unwind，因此 child process tree 會被清理。
- Client disconnect 只停止寫回該 HTTP response，不會刪除 durable Chat state。
- Restart 後，沒有 owner 的 `dispatching` Queue item 會在 drain 前恢復為 `queued`。若某 turn 的 assistant message 已 durable，不會再次送給 Agent。
- 過期或取消提問會解除等待狀態，表單仍會保留在歷史紀錄。佇列中的訊息依序處理。Agent 執行中會拒絕送出表單答案。
- 若持久化的 native Agent session 已不存在，Chat 直接重用 canonical `runner.agent.is_session_invalid_error` classifier，並以 compare-and-clear 只清掉該 stale session pointer。因 Agent turn 可能已有 tool side effect，failed turn 不會自動重播；下一個明確 turn 才建立 fresh session。

## Public projection 與敏感資料

Public Session、Ask、Queue、Event response 都是明確 projection。Native Agent session ID 與 native Ask transport request ID 屬於 internal state，不會由這些 projection 回傳。

Chat API response 不得暴露完整 system prompt、credential、API key 或 process environment。Provider-specific native payload 必須留在 Agent adapter boundary；Browser 只取得 normalized capability / Ask data。

## Tests

`ui/tests/test_chat_service.py` 覆蓋 service 與 HTTP contract，包括 session CRUD、durable Queue recovery、resend idempotency、cancel、Ask timeout/recovery、event cursor、stale Agent-session recovery 與 public projection redaction。Browser fixture 直接重用同一份 production ChatService 與 TaskDraftService schema owner。

# 個人助理 Core：持久連續性與定時工作

本階段讓同一個個人 Core 連接對話、目標、定時推理、明確匯入的證據和通知。它不會自行取得新工具權限，也不是對另一個商業助理的內部架構復刻。

## 1. 工作記憶

已確認送達的完整使用者／角色對話，不依賴角色自主活動是否啟用，保存在
`data/recent_context.sqlite`。一般近期視窗預設為 512 條訊息（256 組交換），可用
`WORKING_MEMORY_WINDOW` 調整。個人 Core 另在同一資料庫保留歷史原文供壓縮及查閱。
設定單一主人時桌面及同一主人 Telegram 私聊共用對話；未設定綁定時，各自的私人會話分開保存。
運行期間以 RAM 為主（單輪不寫磁碟），每累積 8 輪交換或經過 300 秒會自動批次提交至 SQLite（可透過 `ANGELA_RECENT_CONTEXT_BATCH_SIZE`、`ANGELA_RECENT_CONTEXT_FLUSH_SECONDS` 調整），正常關閉 Core 時亦會將剩餘項目一次提交；重啟從磁碟滑動視窗續接。
強制終止後，Core 在啟動時可還原至最近已提交批次，並由既有 outbox 帳本補回已確認送達的近期對話；未確認送達、舊版未標記的交換與一般指令通知不會匯入。明確清除或撤回仍立即持久化，避免刪除的記錄復活。
`/clear` 清空近期視窗，不清除長期記憶；`/forget_episode` 沿用既有來源撤回，
近期投影同步移除相應交換。既有資料不批量匯入，新交換送達後進入 RAM 並按批次保存。

## 2. 目標與排程

已授權私聊可說「每隔30分鐘研究數論」或「30分ごとに整数論を研究して」。
Core 回覆一次性確認 ID，使用 `/goals confirm ID` 確認才建立任務；確認五分鐘到期。
`/goals list` 同時查看本機文字研究與原有已授權任務服務。使用
`/goals show local:ID` 或 `/goals show task:ID` 查看狀態。
文字任務仍支援 `/work add`、show、pause、resume、cancel，且 `ScheduledWork` 區分 `origin`（`owner` 長期任務與 Angela 自己的 `self` 待辦、`kind="todo"` 及 `complete()` 結案），與最多 4 則最早待回訪的角色反思一同投影至 `personal_agenda`（在無新對話時也可依排程安靜保留或關閉反思，且不將反思視為已驗證任務完成）。已驗證主人在 Telegram 或桌面執行記憶與待辦指令時，共用同一條會話鎖及確認送達流程；例如另一端正在回答時，`/clear` 會等該輪完成後才清除近期內容。
既有工具任務仍由原本的 `/task`、`angela-agent` 和授權流程管理，
目標總覽不會合併其工具權限或另行授權。

### Angela 的定時任務列表

已驗證主人私聊中的模型可以呼叫 `manage_scheduled_tasks`，管理同一份
`scheduled-work.sqlite` 持久列表。支援 `create`、`list`、`show`、
`pause`、`resume` 與 `cancel`。最多同時保留 8 個啟用中的角色自訂任務。
每個任務是 Angela 替自己設下的喚醒條件。Core 到期後會將目標和已保存的進度放回她的背景思考。
她可以沿用既有想法、查公開資料或回看自己的筆記，再決定是否發話以及何時再醒。工具結果存入角色日誌。

| 操作 | 傳入欄位 |
| --- | --- |
| `create` | `action` 和 `goal` 必填。`kind` 預設 `text`。`delay_minutes` 預設 `0`，表示 Core 可執行時就開始。`repeat_minutes` 預設 `0`，表示執行一次。重複任務設定 `5` 至 `10080` 分鐘，也可用 `delay_minutes` 指定首次執行的延遲。 |
| `list` | 只需 `action`。 |
| `show`、`pause`、`resume`、`cancel` | `action` 和建立或列出任務時取得的 `task_id`。 |

例如要在 60 分鐘後產生三道數論練習題，可傳 `{"action":"create","goal":"出三道數論練習題","delay_minutes":60}`。
工具以 UTC 的 `next_at` 回報下次執行時間。`show` 提供上次結果 `last_result`。
建立成功只代表喚醒時間已排定。`runs` 為 `0` 時，第一次工作仍待執行。
欄位有誤或功能無法使用時，工具會回傳 `reason` 說明原因。

任務類型包括：

- `text`：喚醒 Angela 接續思考。她可以繼續研究、改變方向、保存進度或安靜等待。
- `reminder`：到期留下提醒內容，無須模型推論。
- `public_search`：依使用者明確提供的公開搜尋字串取得來源摘要。
- `weather`：依使用者明確指定的公開城市取得氣象估計，沿用氣象功能的開關。

Core 已啟用時，到期條件會自行喚醒。重複條件排定下一次喚醒，單次條件觸發後便用完。
Angela 若還想接著做，可以自行選擇下一次喚醒時間。她的主動私聊只送出她選擇分享的內容。
`/work list`、`/work show ID` 仍可查閱喚醒紀錄，原有私聊通知設定仍適用。
上述模型維護的任務只能執行列出的固定工作，不具有 Shell 或 Gateway 指令權限。

在已驗證的私人文字對話，Angela 可以在一次工作流中安靜思考、使用既有工具，也可以用 `send_message` 發一則訊息後繼續工作。
每次 `send_message` 保留正文換行，由平台按單則長度處理。工作流已送過相同內容時，工具回報先前已送達；遇到高度相似的長訊息時，工具會請她只補充新資訊或更正。她可以分次分享不同進展，也可以自行結束工作流。
她也可以用 `write_file` 提出工作區備忘錄，收到使用者的批准後由 Gateway 寫入。
Angela 可用 `memory_note_upsert` 反覆儲存和修訂自己的觀察、計畫和研究進度，自行整理的內容可以省略來源 ID。關於使用者的事實須引用直接來源，更新既有筆記時可沿用已驗證的來源。
她可用 `memory_note_delete` 指定筆記 ID 和目前版本，自行刪除過時或重複的筆記。筆記工具的歷史回執保留操作結果與版本，筆記正文由筆記庫管理。
何時發話由她決定。`end_turn` 結束目前的對話工作流，背景的 `end_wake` 則保存停止狀態，等下一則新訊息或已排定的喚醒。
若一輪工作達到時間或上下文預算，Core 會安排續行。命令仍沿用既有的 Gateway 授權和執行回執。

## 3. 研究及驗證

每次文字研究將新的檢查點及引用過的證據 ID 保存到歷史。
使用者可以為某個任務添加指定證據，或從專用匯入目錄提供一個文字、
Markdown 或 iCalendar 檔案（每份不超過 16 KiB）：

```sh
install -d -m 700 data/autonomy/evidence_import
# 使用者將授權的文件 agenda.ics 複製到上述目錄
.venv/bin/python -m services.mind.work_evidence import TASK_ID agenda.ics
.venv/bin/python -m services.mind.work_evidence add TASK_ID '觀測來源' '觀測文字'
.venv/bin/python -m services.mind.work_evidence list TASK_ID
.venv/bin/python -m services.mind.work_evidence drafts TASK_ID
```

證據包含來源標籤、時間及雜湊，並不代表內容已被獨立驗證。
新證據會使正在執行的舊推論失效；已暫停或待審狀態須由本人恢復。
模型只能根據目標、上一輪檢查點與有限證據產生下一步草稿，不能執行
證據中的指令，不能自行讀取其他文件或聯絡外部服務。
既有 `/task` 提供具明確範圍的來源監測與驗證。本人可將既有任務
的成功唯讀觀測匯入文字研究（不新增查詢或權限）：

```sh
.venv/bin/python -m services.mind.work_evidence import-task WORK_ID SOURCE_TASK_ID
```

匯入的回執證明曾取得該觀測，並不證明來源主張真實。
尚未自動同步兩套任務。日曆、文件、郵件的線上帳號連接亦尚未實作；
目前僅有指定本機快照匯入。

## 4. 通知

在已驗證的 Telegram 私聊使用 `/mind on` 明確啟用聯絡。
文字任務進入待審狀態時只通知一次（每小時最多一條任務通知）。
通知只含任務 ID，不含任務內容或模型草稿。實際內容使用 `/work show ID` 檢視。
`/work remind 30 提醒事項` 建立 30 分鐘後的一次性提醒，不耗用模型推論額度。
提醒與草稿通知遵守忙碌、靜音和既有夜間限制；送出結果未明時不重複發送。
主動協助候選一律先沉澱於本機 `data/autonomy/proactive-notes.sqlite` 私人筆記（`services/mind/proactive_policy.py`），須通過啟用狀態、非前景對話、夜間靜音、沉澱期（預設 300 秒）、信心門檻（≥ 0.75）、冷卻時間（4 小時）、同主題 24 小時去重與每日上限（2 次）後才原子化預留送達。
截至本版，主動通知只在已驗證 Telegram 私聊傳送。

## 5. 常駐 Core

設定好現有模型路由（例如外部 llama-server）及 Telegram 身分後，
在已安裝依賴的原始碼根目錄生成使用者 systemd 服務。先退出正在運行的
舊 Core，再執行：

```sh
mkdir -p ~/.config/systemd/user
.venv/bin/python -m services.mind.daemon unit > ~/.config/systemd/user/angela-core.service
systemctl --user daemon-reload
systemctl --user enable --now angela-core.service
systemctl --user status angela-core.service
```

不使用 Telegram 時，生成 unit 的命令附加 `--no-telegram`。
服務使用同一個 ANGELA_HOME，不會下載模型或取代 llama-server。
系統休眠、電腦關機和模型不可用時不保證工作執行。通常使用者服務隨登入運行。
桌寵重新連到服務（不啟動新的 Core 或 Bot）：

```sh
./start --no-models --attach-core
```

連線端點只在本機 loopback 監聽，憑證寫入本人可讀的私有端點檔，
不印出在日誌。獨立桌面渲染器斷開不會停止 Core。外接模式暫不提供
需要啟動器直接綁定的 KWin 移動表面及實驗性麥克風。
以 `systemctl --user disable --now angela-core.service` 停用，
再以一般 `./start` 啟動原有桌面模式。

## 驗收

```sh
.venv/bin/python -m unittest tests.mind.test_durable_working_context tests.mind.test_phase5_memory_and_integration tests.mind.test_proactive_and_budget tests.mind.test_task_facade tests.mind.test_work_evidence tests.mind.test_work_notifications tests.mind.test_core_daemon tests.mind.test_scheduled_work -v
```

執行 `.venv/bin/python -c 'import json; from services.core.surface_audit import audit_surfaces; print(json.dumps(audit_surfaces(), indent=2))'` 可盤點 Godot 桌寵、Telegram、Qwen3-TTS、心理、動作與沙盒 helper 的本機就緒狀態。
測試使用固定時鐘、模擬推論、SQLite 與既有對話送達接口；背景思考與前景優先的本機 RTX 3090 實測見 `scripts/benchmark_background_budget.py`。

### Prospective memory recall

For verified personal conversations with the local OpenAI-compatible writer and
Mem0, Angela can use a draft follow-up question as a second, private recall
query before delivery. Only a new source-backed result triggers one rewrite.
The latest explicit user correction takes precedence; uncertain or stale
records do not establish a fact. No extra network search, tool action, or
durable draft is created. Empty or duplicate results keep the original reply.
Voice, group, creative, image-augmented and web-evidence turns skip this pass.
Set `ANGELA_PROSPECTIVE_RECALL=0` to disable it.

### 時間參照與記憶修訂

個人記憶保留來源原文、報告時間（recorded_at）、有證據支持的事件日期
（event_on），以及召回的當下時間和上一次召回時間。一般召回僅在 RAM 更新
access timestamp，正常關閉 Core 時合併回 SQLite；突然斷電可能遺失尚未保存的
召回時間，但不會刪除原始記憶。遺忘來源時連同其召回時間永久移除。

Mem0 在語義相關候選內增加小幅近期加權，明確歷史查詢不做近期加權。
對可辨識的偏好修訂，召回舊版本時附帶同一項偏好的有效版本與撤回證據。
known_from / next_report_at 是報告時間界線，不是臆測的現實有效日期；
effective_at_cutoff 表示指定時間點的來源帳本狀態。其他未結構化事實仍以原文、
日期及模型判斷為基礎，不自動將新陳述視為舊事實的覆寫。
既有 dialog SQLite v5 自動遷移到 v6，不覆蓋原文。

### 記憶參照紀錄

私聊成功送達後，Core 在 RAM 保留最新一輪交給回答模型的來源記錄 ID、
時間、偏好版本狀態及是否觸發第二次召回。輸入 `/memory_evidence` 可查看
最多 20 筆參照紀錄與現存原文摘錄；自然語言詢問記憶依據時，本地模型亦可讀取
上一輪參照紀錄。原文從該會話的授權來源帳本重新取得，不複製到另一個記憶庫。
清空近期會話或遺忘來源時清除紀錄；重啟後上一輪紀錄不保留。
紀錄只能證明哪些記憶曾提供給模型，不能證明神經網路實際採用了哪一條。
若新舊證據矛盾，回答應簡短說明支持結論的來源與時間；無法確認時承認不確定。

### 模型主動記憶工具

在已驗證的桌面或 Telegram 私聊，Mem0 和本地 OpenAI-compatible 模型可使用
原生 function calling：`recall_memory(query)`。即使輸入規劃器
認為不需記憶，模型也可以自行選擇查詢詞，取得帶有來源及時間的檢索結果，
最多再改寫一次查詢，然後回答。無結果會明確返回 empty，不會捏造記憶。
這是獨立於公開搜尋的只讀工具；查詢只使用當前授權的個人記憶，
不訪問外部網路，不允許指定身份、其他會話、文件路徑或執行命令。
私人記憶工具調用後不再開放外部搜尋。群組、語音、圖像、外部模型和創作路由不啟用。
`/memory_evidence` 同時顯示上一輪原生記憶／公開名稱查詢的工具名稱及實際觀測狀態（ok、empty、unavailable、denied），不保存查詢詞、完整回傳資料或密鑰。只有上一輪回覆確認送達後才會提供此紀錄；也可以直接詢問 Angela「剛才使用了哪些工具？」。
設置 `ANGELA_NATIVE_MEMORY_TOOL=0` 可關閉，預設開啟。
llama-server 須支援原生工具調用（`--jinja`）；不支援時退回普通回答。


### 自動上下文壓縮

已驗證的主人私聊按時間組合已送達的對話、工具回執和可分享的 Mind 筆記。
工具回執帶有呼叫 ID、觸發訊息 ID、參數、結果及 Angela 明確寫出的簡短意圖。大型結果保留有標註的摘錄。
桌面工具的詳細內容及定時任務執行結果供本機桌面使用。Telegram 可讀取遠端可分享的 Mind 筆記及自己的工具回執。
本機 `recall_memory` 可用 ID 或具辨識度的關鍵字重新查找已壓縮的行動、筆記和任務結果。

固定工具 schema 和 system 指引在請求前綴。接下來放已壓縮摘要和依時間排列的歷史，再放
`consolidated_memory_notes`、`TURN CONTEXT` 等即時資料及帶 UTC 記錄時間的最新使用者輸入。
同一輪的工具呼叫及觀測追加至尾部，伺服器可重用此前送過的前綴。

上下文預算預設 `ANGELA_CONTEXT_TOKENS=131072` 和 `ANGELA_COMPACT_AT=1.0`。
Core 估算既有輸入，並為工具和回答預留空間，在合計接近 128K 時透過本機 `mind` 路由逐批摘要舊歷史。
使用外部 llama-server 時，請讓單一對話可用容量符合此預算，或調低 `ANGELA_CONTEXT_TOKENS`。
摘要會保存並驗證來源前綴，跨輪和重啟都能沿用，直到需要再壓縮或來源改變。近期原文、本輪召回證據及最新使用者輸入會保留。
`/clear` 清除聊天與工具歷史和衍生摘要，遺忘來源會同步移除其工具回執及摘要。
Mind 筆記、定時任務和長期記憶仍按各自的管理方式保存。摘要路由暫時失敗時，原始紀錄仍保存在本機。

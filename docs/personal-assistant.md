# 個人助理 Core：持久連續性與定時工作

本階段讓同一個個人 Core 連接對話、目標、定時推理、明確匯入的證據和通知。它不會自行取得新工具權限，也不是對另一個商業助理的內部架構復刻。

## 1. 工作記憶

已確認送達的完整使用者／角色對話，不依賴角色自主活動是否啟用，保存在
`data/recent_context.sqlite`。預設最多 512 條訊息（256 組交換），依原有
`WORKING_MEMORY_WINDOW` 設定調整。設定單一主人時桌面及同一主人 Telegram 私聊共用資料；未設定綁定時，各自的私人會話分開保存，不跨帳號或群組分享。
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
原生 function calling：`recall_personal_memory(query)`。即使輸入規劃器
認為不需記憶，模型也可以自行選擇查詢詞，取得帶有來源及時間的檢索結果，
最多再改寫一次查詢，然後回答。無結果會明確返回 empty，不會捏造記憶。
這是獨立於公開搜尋的只讀工具；查詢只使用當前授權的個人記憶，
不訪問外部網路，不允許指定身份、其他會話、文件路徑或執行命令。
私人記憶工具調用後不再開放外部搜尋。群組、語音、圖像、外部模型和創作路由不啟用。
`/memory_evidence` 同時顯示上一輪原生記憶／公開名稱查詢的工具名稱及實際觀測狀態（ok、empty、unavailable、denied），不保存查詢詞、完整回傳資料或密鑰。只有上一輪回覆確認送達後才會提供此紀錄；也可以直接詢問 Angela「剛才使用了哪些工具？」。
設置 `ANGELA_NATIVE_MEMORY_TOOL=0` 可關閉，預設開啟。
llama-server 須支援原生工具調用（`--jinja`）；不支援時退回普通回答。


### 自動上下文壓縮

設定 `ANGELA_CONTEXT_TOKENS=65536` 為 llama-server 的實際單會話上下文，
`ANGELA_COMPACT_AT=0.70` 為壓縮觸發比例（以本機多語言字節估算，
並非 Qwen tokenizer 的精確 token 數）。在已驗證主人私聊的本地文字模型，
達到預算時將較早的對話交給同一模型摘要，保留最近原文、最新使用者輸入及
本輪檢索證據。已壓縮的前綴摘要可在後續請求中重用，避免每輪重複推論；
摘要僅存在 RAM，清除、遺忘或來源前綴變更即失效。原始近期視窗仍於正常
關閉時保存，重新啟動時按需要重新生成摘要。摘要不是經驗證事實，不寫入 Mem0。
若摘要失敗，僅本輪省略早期內容，原始記憶不刪除。工具結果超出可用估算
預算時提示改寫查詢，不截斷使用者最新輸入。舊的固定訊息數設定仍受尊重，
建議將已有的 `WORKING_MEMORY_WINDOW=20` 調整為 512。

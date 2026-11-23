# Angela 自主代理 v0.1

`angela-agent` 在獨立 Python 服務執行任務。關閉 Godot、聊天視窗或終端機後，服務仍可依排程工作。任務、檢查點、來源、批准和工作偏好保存在本機。這個版本沿用 Angela 的 Core、SENNMEM 和 Tool Gateway。

## 建立和管理任務

可用 `.venv/bin/angela-agent serve` 在前景啟動服務。另一個終端機可執行以下命令。桌寵內將 `.venv/bin/angela-agent` 換成 `/task` 即可使用相同任務語法。帶有空格的目標請使用引號。

```bash
.venv/bin/angela-agent create "審查計算函式並執行現有測試" --review calc.py --grant '{"tool":"run_tests","role":"coding","arguments":{"path":"test_calc.py","files":["calc.py"]}}'
.venv/bin/angela-agent create "追蹤發版說明是否已就緒" --watch release.md --until-text READY --every 300 --runs 24 --ttl 86400
.venv/bin/angela-agent create "追蹤 CPython 議題，結案時完成" --issue https://github.com/python/cpython/issues/96279 --standing-read --until-state closed --every 3600 --runs 168 --ttl 604800
.venv/bin/angela-agent list
.venv/bin/angela-agent show TASK_ID
.venv/bin/angela-agent notes TASK_ID
```

檔案位置是 `$ANGELA_HOME/tool_workspace/`。讀取、程式審查、執行測試和寫入都要指名目標。多檔測試也須逐一列出依賴檔。研究來源可使用 Python 或 Godot 官方文件的完整頁面網址，以及一個公開 GitHub Issue 的完整網址。每個新的任務都從使用者授予的來源及操作建立權限。

| 需求 | 用法 |
| --- | --- |
| 延後開始 | `--at 2026-12-01T09:00:00+09:00` |
| 等待另一個任務成功 | `--after TASK_ID`，可重複指定 |
| 由訊息喚醒 | `--on message`。只傳遞事件 ID，聊天正文保留在 Core |
| 由監測到的來源變更喚醒 | `--on change:MONITOR_TASK_ID`。首次建立的觀測作為比較基準 |
| 接收其他本機整合事件 | 建立時 `--on release-ready`，發生時執行 `wake release-ready UNIQUE_EVENT_ID` |
| 調整資源 | `--runs`、`--ttl`、`--seconds`、`--tokens`、`--priority` 和 `--notify-every` |
| 暫停、恢復、撤銷 | `pause TASK_ID`、`resume TASK_ID`、`cancel TASK_ID` |
| 查核已提交操作 | `receipt TASK_ID EXECUTION_ID` 可查到已終止任務的 Gateway 回執 |
| 明確授予本機模型草擬程式 | `--review calc.py --use-model`，只產生供人檢視的 diff |
| 成功時自動保存任務經驗 | `--remember-result`，將最後一輪有新證據的已驗證回執寫入個人記憶 |

一次性檢查預設執行一輪。定期任務需搭配 `--every` 或 `--on` 以及 `--runs`。持續追蹤的條件用 `--until-text` 或 `--until-state` 描述，適用於一個授權來源。符合條件會提早完成。耗盡輪數仍未命中時，任務標為失敗，最後一次有來源的觀測仍可查閱。預設工作者以確定性的檢索、比對和程式分析執行，待機及定期檢查均無須持續運行 LLM。

## 批准與執行回執

`--standing-read` 是使用者對所列公開 URL 的限時讀取授權。未選擇此項時，外連會停在人工批准。Gateway 只讀公開 GitHub Issue 的指定欄位與已授權的官方文件頁。沒有附帶憑證、留言正文、外部發布或任意網路工具。每次寫入指定檔案都需要新的 L2 預覽。桌面會顯示操作與完整目標，CLI 可由 `show TASK_ID` 查得批准所需的三個 ID。

```bash
.venv/bin/angela-agent create "把已核准的文字存為便條" --write notes.md "候選版本已就緒"
.venv/bin/angela-agent approve TASK_ID EXECUTION_ID REQUEST_ID
.venv/bin/angela-agent deny TASK_ID EXECUTION_ID REQUEST_ID
```

一次執行 ID 對應到同一組操作和參數。Gateway 在執行前寫下意圖，並在執行後提交回執。服務若在兩者之間中斷，重新派工只取回既有回執，或標記為結果不確定交由人工核對。暫停會撤回待批請求，恢復後須使用新預覽。取消後授權永久撤銷。已開始且完成的外部操作仍可能留下效果，可依執行 ID 查核。超過時間、嘗試次數或授權有效期後，排程停止。[任務 Gateway 與 Codex 沙盒](tool-gateway.md)

## 研究、工作偏好與長期記憶

研究 Worker 只在獲准的來源內檢索相關段落。監測 Worker 比較前後兩次觀測，程式 Worker 能檢查 Python 原始碼、提出可讀的修改草案、驗證核准的寫入或沙盒測試。工作上下文含該步驟的目標、完成條件、預算，以及已宣告依賴的檢查點。內建 Worker 是受信任的 Python 元件，任務提供的程式只在 M4 測試沙盒內執行。

每項發現記錄來源、觀測時間、雜湊、可信度、執行結果與副作用。重複觀測不重複顯示為新筆記。建議與 diff 可在 `notes` 查看，後續操作須另建具體任務。新內容、引用、原始碼註解與測試輸出都屬證據資料，不能改變工作步驟、授權或審批結果。

對接其他本機程式時，可在 `create` 指定 `--request-id`。同一使用者用相同 ID 重送同一份任務規格會取得原任務，不會延長原授權；若規格不同則拒絕該次提交。

```bash
.venv/bin/angela-agent feedback TASK_ID evidence_first
.venv/bin/angela-agent feedback TASK_ID changes_only --future
.venv/bin/angela-agent remember TASK_ID NOTE_ID
.venv/bin/angela-agent recall TASK_ID NOTE_ID
```

`evidence_first` 優先列出有行號的來源，另支援 `brief`、`detailed`、`changes_only`。`--future` 明確將這項方法沿用到同一使用者之後建立的任務。普通聊天不修改策略。

建立任務時可加上 `--remember-result`，讓服務在任務成功後，自動把最後一輪新增或改變的已驗證回執寫入該使用者的 SENNMEM L2–L1 圖。任務完成狀態與待保存清單在同一筆交易提交。記憶插件暫時無法寫入時，服務會保留清單，並於恢復後補寫。也可以事後用 `remember` 挑選單筆筆記。兩種方式都只保存來源、時間、雜湊與可驗證的執行事實。外部文件的主張與修改建議留在任務筆記。桌面 Core 使用既有角色和關係記憶呈現通知。Worker 不能查閱私人對話或心理資料。

## 背景服務與模型

`angela-agent unit` 會依目前安裝位置產生 systemd 使用者服務。安裝後隨使用者工作階段啟動。

```bash
mkdir -p ~/.config/systemd/user
.venv/bin/angela-agent unit > ~/.config/systemd/user/angela-agent.service
systemctl --user daemon-reload
systemctl --user enable --now angela-agent.service
systemctl --user status angela-agent.service
```

服務預設同時執行最多三個任務，可在前景模式透過 `serve --concurrency 1` 至 `8` 調整。systemd 單元限制整個服務的 CPU、記憶體及程序數，程式測試另受 Rootless Podman 的單次資源與網路限制。服務使用者的 UID 是本機控制通道的身分邊界。應用家目錄下的 `data/orchestrator/` 保存排程與筆記。任務執行與批准帳本由獨立 Gateway 管理。[systemd 資源限制](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)

若要產生模型草案，需由操作人員先啟動相容的本機 llama.cpp 模型，在服務環境設定 `ANGELA_AGENT_MODEL_PORT` 和選用的 `ANGELA_AGENT_MODEL_NAME`，並在該任務選擇 `--use-model`。模型只收到本步的目標與所選 Python 檔案。呼叫前從本機 tokenizer 計算輸入與輸出預留量，持久扣除預算。模型輸出經語法檢查後以 diff 呈現。模型沒有工具、寫檔或批准介面。

## 實作與測試

SQLite 在交付工作前提交狀態和租約。單一排程器鎖保護復原流程，不同任務可平行。工作停止意圖與任務狀態在同一筆交易寫入，服務啟動及運行時會把尚未送達的撤權交給 Gateway。Core 透過經本機 UID 驗證的控制通道讀取事件，再透過原有 WebSocket 把活動與批准預覽送到 Godot。關閉視窗不會結束服務。通知確認游標、未完成任務和待批預覽都可跨重啟恢復。[任務資料庫](../services/orchestrator/task_manager.py) · [排程器](../services/orchestrator/scheduler.py) · [派工與驗證](../services/orchestrator/dispatcher.py)

```bash
.venv/bin/python -m pytest tests/orchestration tests/security/test_task_gateway.py
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_godot_desktop.py
```

# 模組與執行流程

## 對話與插件

桌面、console 與聊天平台透過適配器將訊息交給 `AdapterRuntime`。對話協調器以平台身分與會話範圍向 Mem0 召回記憶，根據獲准讀取的證據請心理插件規劃反應，再交給模型產生回覆。確認送達後，來源帳本保存使用者原話，Mem0 索引引用同一來源 ID。聊天核心透過記憶契約呼叫它。 [對話核心](../services/core/chatbot/chat_service.py) · [Mem0 適配器](../packages/plugins/memory/mem0_backend.py) · [集中配置](deployment.md)

桌面使用 `desktop:local` 身分，在相同 `ANGELA_HOME` 下重新啟動可沿用同一本機使用者資料。預設桌面專用儲存目錄為 `data/desktop/`。各平台保有自己的身分範圍與送達帳本。

### 對話適配器介面

新的對話適配器透過 [`adapter_support`](../services/core/chatbot/adapter_support.py) 使用這組介面：

| 邊界 | 入口 | 責任 |
| --- | --- | --- |
| 平台接入 | Telegram、Godot、console 或各聊天平台的適配器 | 驗證來源與存取權限，決定身分與會話範圍，將圖片轉成二進位資料與 MIME 類型。平台專用功能（如 Telegram 私測邀請與群聊發言判斷）仍留在適配器。 |
| 合併與去重 | `DebouncedDispatcher.submit(...)` 或平台自己的合併器 | 可將短時間內同一身分、同一會話的訊息合併。送入核心時帶上整批已保留的事件識別；已對應到送達紀錄的重試單獨處理。 |
| 共同對話入口 | `await runtime.handle_message(message, delivery)` | `AdapterMessage` 攜帶身分、會話、文字、附件、事件識別和群聊／語音上下文；`AdapterDelivery` 提供文字回傳及可選的輸入狀態、角色表現回呼。 |
| 回覆與持久化 | `AdapterRuntime` → `ConversationCoordinator` / `DeliveryOutbox` | 由執行器安排會話順序、指令與模型路由。只有傳送獲平台確認後，才把對話提交至工作上下文與持久化流程。發送結果不確定時不自動重發。 |

`send_text` 須在平台接受訊息後才返回，失敗則拋出例外。`handle_message` 回傳的是本輪是否已處理，而非是否生成了新答案；例如重試遇到已完成的紀錄也會回傳 `True`。原本的 `process_message(...)` 關鍵字介面保留作相容入口，不再由專案內的適配器使用。此介面只用於 Python 內部，不改動 Godot 的事件格式、CLI 參數或資料庫結構。

## 桌面協議

`angela-desktop` 將 Godot 專案匯入暫存目錄，建立隨機權杖，啟動本機服務和桌寵，視窗關閉時結束兩者。Godot 的 `res://assets` 使用專案內的相對連結，指向根目錄的公開素材。wheel 會把實際素材打入桌面包。可在 Godot 編輯器直接開啟 [project.godot](../apps/desktop/project.godot)。

分開開發兩個程序時，在同一個終端機設定 `ANGELA_DESKTOP_TOKEN` 後啟動 `.venv/bin/angela-core`，並讓 Godot 繼承相同權杖。獨立服務預設使用 `127.0.0.1:41321`，可用 `ANGELA_DESKTOP_PORT` 指定埠。整合啟動器預設請作業系統分配可用埠。

Godot 使用原生 WebSocket。每個文字訊息是一個 UTF-8 JSON 物件，含 `type` 和 `payload`，上限 64 KiB。權杖在第一個訊息驗證，連線成功後才能交談或要求工具。開發可用 `angela-core --mock` 切換示範回覆。既有 JSON Lines 客戶端可使用 `--transport jsonl` 啟動相容服務。

| 用途 | 客戶端發送 | 核心回傳 |
| --- | --- | --- |
| 登入 | `session.hello` | `session.ready` |
| 對話 | `chat.send` | `avatar.state`、`avatar.action`、`avatar.emotion`。`speech.start` 和 `speech.end` 標示 `chat.reply` 文字開始送達與結束。 |
| 工具 | `tool.request` | L0/L1 回傳 `tool.result`，L2 傳送 `tool.approval_requested`，附請求 ID 與固定參數 |
| 決定 | `tool.approval` | `tool.result` |
| 語音輸出 | `voice.configure`、`voice.playback.ack`、`voice.playback.started` | `voice.playback.*`、`voice.error` |
| 實驗麥克風輸入 | `voice.microphone`、`voice.capture.*`、`voice.interrupt` | `voice.transcript.partial`、`voice.transcript` |
| 錯誤 | | `error` |

事件結構見 [events.schema.json](../packages/protocol/events.schema.json)、[avatar.schema.json](../packages/protocol/avatar.schema.json)、[tools.schema.json](../packages/protocol/tools.schema.json) 和 [voice.schema.json](../packages/protocol/voice.schema.json)。

桌面適配器從既有聊天執行器訂閱回覆與心理插件產生的角色提示。`StateManager` 將生命週期轉為事件。Godot 在本機選擇骨架動作、混合表情並控制嘴型。這組說話事件標示文字呈現週期；啟用朗讀時，實際嘴型由播放時鐘驅動。KWin Bridge 由桌面啟動器按需建立，只有它和 KWin 腳本負責自主移動。[角色與 Wayland 平台實作](desktop-wayland.md)

## 工具執行

自主代理獨立於 Core 和 Godot。常駐排程器從 SQLite 派發具有執行 ID 的任務給 Research、Coding 及 Monitoring Worker。桌面 Core 收到私人控制通道的狀態後，透過 WebSocket 發出 `agent.idle`、`agent.planning`、`agent.researching`、`agent.working`、`agent.awaiting_approval`、`agent.task_completed` 和 `agent.task_failed`。Godot 用 `agent.approval` 回傳針對單次操作的人工決定，並以 `agent.ack` 確認通知送達。[自主代理](autonomous-agent.md) · [事件格式](../packages/protocol/agent.schema.json)

Gateway 在已驗證桌面連線的子程序中執行，並提供 `SandboxGateway`（root 擁有且雜湊釘選的 `codex-linux-sandbox` + loopback managed allowlist proxy + 三種核准模式與 Guardian fail-closed 覆核）與 `PersonalDialogueTurn` 的 `GatewaySandboxBridge` 整合，詳見[開發工作區、L0–L3 權限、Codex 沙盒與核准](tool-gateway.md)及[個人代理 Core 架構](personal-agent-architecture.md)。本機各介面就緒狀態可由 `services/core/surface_audit.py` 盤點。

## 語音

正式路徑由鍵盤或已授權的自主行為提供內容。Core 分句合成日語，Godot 回傳音訊接收進度，按播放時鐘更新字幕與嘴型。朗讀偏好和自主發言規則在正式路徑生效。

`--experimental-microphone` 僅啟用當次工作階段的輸入模組。啟動器同步設定 Godot 音訊驅動、麥克風場景和 Core 的收音能力。實驗桌寵在 WebSocket 握手宣告 `voice.live.v2`，收到 Core 的 `voice.live.supported` 後才開放麥克風按鈕。使用者開麥後，Godot 才會偵測發話並傳送當句 PCM。Core 只將最終轉寫交給聊天服務。斷線時關閉裝置，重新連線需再次按鈕。[Godot 輸入控制](../apps/desktop/scripts/ExperimentalVoiceControls.gd) · [Core 收音工作階段](../services/core/desktop_microphone.py)

變更辨識引擎或句尾偵測時，正式模式的驗收條件是在沒有 Whisper 與麥克風串流的環境下，鍵盤對話仍能朗讀，字幕與嘴型仍隨聲音播放。停用收音時收到舊客戶端的輸入事件，Core 應保持當前的對話與播放進度。實驗模式另驗收開關、轉寫、插話與裝置釋放。[語音引擎、設定與驗收](voice.md)

## 桌面感知與認知週期

已認證的 Godot 連線協商 `autonomy.v1`。Python 在使用者授權後接收 portal 限定的畫面，將物件與高階意圖轉成角色技能；Godot 和 KWin 回報實際完成或中斷。點擊反射在本機當幀發生。長期任務與 SENNMEM 只接受已核對的執行證據。[模組、權限與重放測試](screen-aware-runtime.md)

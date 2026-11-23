# 模組與執行流程

## 對話與插件

桌面、console 與聊天平台透過適配器將訊息交給既有的 `AdapterRuntime`。對話協調器使用平台身分與會話範圍呼叫記憶插件，根據獲准讀取的證據請心理插件規劃反應，再交給模型產生回覆。送達後的資料提交由原有送達流程管理。維護對話流程可從 [chat_service.py](../services/core/chatbot/chat_service.py) 開始，兩個插件的建立入口在 [plugin_manager.py](../services/core/plugin_manager.py)。

桌面使用 `desktop:local` 身分，在相同 `ANGELA_HOME` 下重新啟動可沿用同一本機使用者資料。預設桌面專用儲存目錄為 `data/desktop/`。各平台保有自己的身分範圍與送達帳本。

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
| 語音 | `voice.configure`、`voice.capture.*`、`voice.interrupt`、`voice.playback.ack` | `voice.transcript`、`voice.playback.*`、`voice.error` |
| 錯誤 | | `error` |

事件結構見 [events.schema.json](../packages/protocol/events.schema.json)、[avatar.schema.json](../packages/protocol/avatar.schema.json)、[tools.schema.json](../packages/protocol/tools.schema.json) 和 [voice.schema.json](../packages/protocol/voice.schema.json)。

桌面適配器從既有聊天執行器訂閱回覆與心理插件產生的角色提示。`StateManager` 將生命週期轉為事件。Godot 在本機選擇骨架動作、混合表情並控制嘴型。這組說話事件標示文字呈現週期；啟用朗讀時，實際嘴型由播放時鐘驅動。KWin Bridge 由桌面啟動器按需建立，只有它和 KWin 腳本負責自主移動。[角色與 Wayland 平台實作](desktop-wayland.md)

## 工具執行

自主代理獨立於 Core 和 Godot。常駐排程器從 SQLite 派發具有執行 ID 的任務給 Research、Coding 及 Monitoring Worker。桌面 Core 收到私人控制通道的狀態後，透過 WebSocket 發出 `agent.idle`、`agent.planning`、`agent.researching`、`agent.working`、`agent.awaiting_approval`、`agent.task_completed` 和 `agent.task_failed`。Godot 用 `agent.approval` 回傳針對單次操作的人工決定，並以 `agent.ack` 確認通知送達。[自主代理](autonomous-agent.md) · [事件格式](../packages/protocol/agent.schema.json)

Gateway 在已驗證桌面連線的子程序中執行，詳見[開發工作區、L0–L3 權限、Codex 與 Rootless Podman](tool-gateway.md)。

## 語音

桌寵支援文字、按鍵錄音與連續日語語音。麥克風資料經本機 WebSocket 傳至 whisper.cpp，辨識結果與鍵盤輸入共用 Chatbot、人格及私人記憶。Open JTalk 合成日語 PCM，Godot 按實際播放位置更新嘴型並接受插話。啟動、授權與驗收方式見[語音說明](voice.md)。

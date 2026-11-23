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
| 工具 | `tool.request` | 通知 `tool.request`，再傳送 `tool.approval_requested`，附請求 ID 與固定參數 |
| 決定 | `tool.approval` | `tool.result` |
| 錯誤 | | `error` |

事件結構見 [events.schema.json](../packages/protocol/events.schema.json)、[avatar.schema.json](../packages/protocol/avatar.schema.json) 和 [tools.schema.json](../packages/protocol/tools.schema.json)。

桌面適配器從既有聊天執行器訂閱回覆與心理插件產生的角色提示。`StateManager` 將生命週期轉為事件。Godot 在本機選擇骨架動作、混合表情並控制嘴型。桌面目前以文字呈現回覆，這組說話事件標示文字呈現週期。KWin Bridge 由桌面啟動器按需建立，只有它和 KWin 腳本負責自主移動。[角色與 Wayland 平台實作](desktop-wayland.md)

## 工具執行

預設政策只列出 `system_name` 與 `utc_time`。桌寵收集當次操作者的決定，閘道重新檢查政策後，直接以固定參數執行程式。核准綁定發出請求的連線，預設 60 秒到期，只能消耗一次。審計檔在應用目錄的 `logs/tool_gateway.jsonl`，只記錄時間、動作、請求 ID、工具名稱與執行模式。[預設政策](../services/tool_gateway/policies/default.yaml)

Linux 預設模式 `local` 在主機執行這兩個唯讀工具。要使用容器，請依 Containerfile 裡的離線指令以靜態 BusyBox 建立本機映像，再將政策的 `sandbox` 設為 `container`。此模式透過 rootless Podman，以唯讀檔案系統、停用網路和非 root 身分執行。[Containerfile](../infra/sandbox/Containerfile)

## 語音

語音以可獨立呼叫的 Python 介面提供。桌面聊天預設使用文字。辨識使用 whisper.cpp 及本機模型，輸入為 16 kHz、單聲道、16-bit PCM WAV。合成預設使用 eSpeak NG 的中文普通話聲音 `cmn`，回傳 WAV 位元組。嘴型介面把 WAV 的音量轉成有時間戳的 `mouth_open`，範圍為 0 至 1，結尾會閉嘴。

```python
from pathlib import Path

from services.voice.asr import transcribe
from services.voice.lipsync import mouth_frames
from services.voice.tts import synthesize

text = transcribe(Path("recording.wav"), Path("data/models/whisper/ggml-tiny-q5_1.bin"), language="zh")
audio = synthesize(text, voice="cmn")
frames = list(mouth_frames(audio))
```

本工作副本已具備執行檔與辨識權重。新環境需安裝 `whisper-cli` 和 `espeak-ng`，並提供多語模型。[whisper.cpp](https://github.com/ggml-org/whisper.cpp) · [多語模型](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-tiny-q5_1.bin) · [eSpeak NG](https://github.com/espeak-ng/espeak-ng)

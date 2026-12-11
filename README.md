# Angela

Angela 是以 Godot 製作的 Linux 桌面角色，也提供本機文字介面與獨立的聊天平台適配器。桌面與平台共用 Python 對話核心、本機 Mem0 記憶及角色心理插件。

## 快速啟動

在 Linux x86-64 或 ARM64 上 clone 本倉庫，進入目錄後執行：

```bash
./start
```

首次啟動需要 Python 3.10 以上、系統 CA 憑證與網路。啟動器會驗證下載內容，準備 Godot 4.7.2、Python 3.12、鎖定的依賴，以及對話、圖片辨識和語音所需的推理器與權重。公開模型和推理器合計約 5.7 GB。首次編譯 `whisper-cli` 需要 CMake、C/C++ 編譯器與建置工具。下載的 Qwen 語音執行檔需要 glibc 2.38 以上和 OpenBLAS runtime。Ubuntu 24.04 可使用 `cmake`、`build-essential` 和 `libopenblas0-pthread`。

乾淨環境會使用內建角色，透過本機 Qwen3-VL 對話與辨識圖片，並用 Luna 聲線朗讀日語。點一下角色開啟對話框。再點角色、按 × 或按 Esc 可收起對話框。按 F3 可預覽角色動作。只想試桌寵時，用 `./start --no-models --mock` 即可跳過模型配置。

```bash
./start --no-models --playground
./start --no-models --standalone --action walk --emotion happy
./start --headless --quit-after 30
```

Wayland 的透明桌寵模式需要 C++17 編譯器和 Wayland 開發程式庫，例如 Ubuntu／Debian 的 `g++`、`libwayland-dev`。支援的 KDE Plasma 工作階段還提供全域視線追蹤和角色視窗移動。X11 或缺少 Wayland 擴充依賴時會開啟一般視窗，也可用 `./start --windowed` 指定。[Wayland 設定](docs/desktop-wayland.md)

## 連接對話模型

未配置遠端模型時，桌面預設使用本機 Qwen3-VL-4B-Instruct。若要使用 GPT-5.4 並以 GPT-5.4 mini 備援，將 `config.example.toml` 複製為 `config.toml`，把 `[models]` 的 `mode` 設為 `"configured"`、`profile` 設為 `"config/openai.toml"`，再於 `.env` 填入 `OPENAI_API_KEY`。 [模型路由、其他供應商與舊配置轉換](docs/deployment.md)

本機文字介面可用 `.venv/bin/angela-console` 啟動。

## 聊天平台

在 `config.toml` 啟用平台及填寫允許名單，在 `.env` 填入憑證。Aevnema 移植的 14 個平台共用 Angela 的對話核心。一般 `./start` 會同時啟動桌寵與已啟用的平台，關閉桌寵時會一併停止由它啟動的 Bot。只開桌寵用 `./start --no-bot`，只開 Bot 用 `./start --bot`。

```bash
./start --bot --check
./start --bot
```

平台模式會安裝鎖定的 Python 依賴，可在無桌面的主機前景執行，並沿用已配置的雲端模型或既有的本機 Qwen3-VL。使用 `./start --bot --local-model` 可指定本機推理。 [平台與設定表](docs/messaging-platforms.md)

## 選用模型與素材

若本機已有 Angela PMX 和同目錄的貼圖，`./start` 會自動載入。也可用 `./start --avatar /path/to/character.glb` 指定有權使用的 GLB、VRM 1.0 或本機支援的 PMX。乾淨 clone 會顯示內建的公開角色。 [角色模型路徑與授權](docs/desktop-character.md#人物模型)

您可以嘗試在這裏下載模型 https://vrcmods.com/item?action=dl&id=585 該鏈接爲建議，並非必須，模型發佈者與我本人沒有任何聯繫。


| 功能 | `./start` 的預設配置 |
| --- | --- |
| 日語朗讀 | Qwen3-TTS-12Hz-0.6B-CustomVoice [語音部署](docs/voice.md#angela-日語聲線) |
| 麥克風辨識 | 本機 `whisper-cli` 與 Whisper 多語 small、tiny Q5_1 權重。啟動時使用 `./start --experimental-microphone`，再點麥克風開始收音。 [語音部署](docs/voice.md) |
| 螢幕圖片辨識 | Qwen3-VL-4B-Instruct 的 Q4_K_M 權重、Q8_0 投影及 `llama-server`。 [視覺模型安裝](docs/screen-aware-runtime.md#模型與研究取捨) |

換到同機器的新 clone 時，可用 `ANGELA_MODEL_SOURCE=/path/to/previous/checkout ./start` 複製並驗證舊目錄裡已備妥的權重。加上 `--offline` 將安裝限定於本機快取和檔案。私人 Stellar 聲音包、角色美術、私人記憶與劇情資料庫由使用者自行管理。

## 螢幕探索

部署本機視覺模型後，點角色 →「感知」選擇分享來源。Angela 會在本機找出值得注意的物件，視情況靠近、轉身或蹲看。專注時點她會立刻嚇一跳。「自主」可切換安靜模式、調整時段和發言頻率。執行 `./start --playground` 可離線重播同一套技能。 [感知、隱私與驗收](docs/screen-aware-runtime.md) · [工作臺操作](docs/screen-playground.md)

## 聯網搜尋（模型工具呼叫）

使用已配置的單一本機 OpenAI-compatible Qwen4 路由時，
在已驗證的個人桌面或 Telegram 私聊，主回答模型可選擇直接回答，
也可自行呼叫具名 `search_web` 工具。Core 驗證參數、執行唯讀公開查詢，
將搜尋服務原本的結果以對應的 tool observation 回傳同一模型，讓模型自行判斷相關性，
不再以逐字名稱匹配過濾搜尋結果。查詢仍限目前對話中可公開的名稱，以避免傳送私密資料。
每輪最多一次查詢、不會執行任意命令或開啟任意網址，不會把記憶或整段聊天送到搜尋服務。
模型自己選擇是否查，而不是由前景名稱辨識器自動觸發。
設計參考 [OpenHands SDK 的 ToolDefinition、Action、Observation、Executor](https://github.com/OpenHands/docs/blob/main/sdk/guides/custom-tools.mdx)
及 [Agent.step](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-sdk/openhands/sdk/agent/base.py)，
本專案獨立實作此唯讀工具，未引入 OpenHands 依賴或其開發工具。

例如可正常聊天「我最近在讀八目迷的小說」。需使用支援原生 function calling
的本機 llama-server 與模型聊天模板（Qwen4 建議原先的 `--jinja`）。
若模型無法支援工具格式，回退為普通聊天，明確的 `/search 八目迷` 仍可使用。
其他模型路由暫沿用原先的公開專名查詢。
在對話說「不要搜尋」禁止該輪查詢；`.env` 的 `ANGELA_AUTO_PUBLIC_LOOKUP=0`
關閉普通聊天的聯網工具，不影響明確的 `/search`。
搜尋結果是外部未驗證摘要，並非模型親身經歷。

已授權的本機對話還可使用 `read_webpage` 讀取選中的公開 HTTPS 網頁、
`search_knowledge` 檢索已登記且可讀的本機文件庫，以及 `get_weather`
查詢已啟用的公開城市氣象。這些工具的觀測附有範圍限制與來源。
`manage_scheduled_tasks` 維護持久化定時任務列表，支援單次或重複喚醒，
可執行有界文字工作、提醒與明確請求的公開查詢。見 [個人助理 Core](docs/personal-assistant.md#angela-的定時任務列表)。

## 自主任務

單一主人模式同時支援桌寵與已驗證 Telegram 私聊的持久工作記憶。
在 `.env` 設定 `ANGELA_TELEGRAM_MIND_USER_ID`，並在 `config.toml`
啟用 Telegram 白名單與相同數字 ID。近期對話預設保留 512 條訊息（256 組交換），
由 `WORKING_MEMORY_WINDOW` 設定；平時在 RAM 運行並定期批次落盤（預設每 8 輪交換或 300 秒），正常關閉及異常中斷重啟均可還原至最近已提交批次與已確認送達紀錄。背景思考（預設間隔 300 秒、每日額度 60）與主動通知由 `/mind on`、`/mind off` 控制。

- 「每隔30分鐘研究數論」會提出待確認的文字研究目標。
- `/goals list` 查看本機文字任務、角色未完成的反思及既有任務狀態。
- `/goals show thought:ID` 瀏覽一項角色反思；遠端不顯示本機私人筆記。
- `/work remind 30 提醒事項` 設定一次性提醒。
- 可匯入個別任務的文字、Markdown 及 iCalendar 快照，保存來源與草稿記錄。

常駐 Core 可以在關掉桌寵後繼續運行，重新開啟桌寵時連回同一 Core，
而不是建立第二個角色。配置、設定 systemd、重新連線、停止服務及測試見
[個人助理 Core 完整教程](docs/personal-assistant.md)；個人代理架構、沙盒與核准設計見
[個人代理 Core 架構](docs/personal-agent-architecture.md)與[開發工具與沙盒核准](docs/tool-gateway.md)。
線上日曆／郵件帳號同步及自動驗證開放式文字研究仍未實作。

桌面角色在 Core 啟動後即可自行留下疑問、回訪先前的念頭，並依據收到的回覆修正下一步。在聊天框問「你在想什麼？」可聽她用日語回答。從「工具 → 共享展牆」能看到她與你對同一份作品的編輯歷史，也可以問「你為什麼這樣排？」。[角色 Core 的設計、驗收與回退](docs/character-core.md)

獨立的 Python 排程服務可在關閉桌寵後繼續研究、監測及執行已授權的開發工作。桌面聊天框可輸入 `/task help`，終端機可用 `.venv/bin/angela-agent list` 查看任務。例如，輸入 `/task create "追蹤發版條件" --watch release.md --until-text READY --every 300 --runs 24` 可定期檢查授權工作區中的文件。符合條件時，Angela 會主動報告結果。[設定服務、批准、研究筆記與恢復](docs/autonomous-agent.md)

## 專案結構

| 位置 | 職責 |
| --- | --- |
| `services/orchestrator/` | 持久化目標、計畫、排程、條件喚醒、派工與結果驗證。 |
| `services/workers/`、`services/proactive/` | 分工研究、程式與監測，保存研究證據、變更和工作偏好。 |
| `apps/desktop/` | Godot 場景、角色控制、聊天氣泡與工具核准介面。 |
| `services/core/` | `agent.py` 服務桌面連線，`adapters/` 連接各平台，`chatbot/` 處理對話、回覆與送達。 |
| `services/mind/` | 管理桌面角色身分、筆記與來源、思考排程、作品版本與行動回執。 |
| `services/desktop_bridge/`、`infra/kwin/` | KDE Wayland 跨螢幕視線追蹤、自主移動與視窗規則。 |
| `packages/plugins/` | `memory/` 串接 Mem0 與對話來源帳本，`psychology/` 負責角色反應與心理狀態。 |
| `third_party/mem0/` | 隨原始碼提供的 Mem0 OSS 套件和授權。 |
| `services/tool_gateway/` | 具名工具、四級權限、Rootless Podman、`codex-linux-sandbox` 沙盒與 managed allowlist proxy、三種核准模式、Guardian fail-closed 覆核、人工批准與審計。 |
| `services/voice/` | 本機串流語音辨識、分句合成與嘴型時間序列。 |
| `packages/protocol/` | 桌面事件、工具與角色狀態的 JSON Schema，以及核心與插件共用的 Python 契約。 |
| `assets/`、`local_assets/` | 公開美術與動畫、僅供本機使用的私人素材。 |
| `infra/sandbox/`、`tests/`、`scripts/` | 沙箱映像建置、各模組與跨服務測試、工作副本啟動腳本。 |

桌面連線、語音介面及資料邊界見[架構說明](docs/architecture.md)。劇情語料與圖查詢見[記憶插件說明](packages/plugins/memory/README.md)。模型與第三方程式的來源見 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。

## 使用記憶庫

Mem0 將已送達的使用者原話索引到本機 Qdrant，既有對話會按原身分與會話重新建立索引。可用 `/memory_status`、`/episodes`、`/forget_episode` 操作對話記憶；預設不預載電影劇情，可按配置查詢有來源的文件庫。舊 SENNMEM 發佈可在本機匯出成 Mem0 文件庫。 [記憶遷移與 BGE-M3 設定](docs/deployment.md)

原始碼啟動的資料預設儲存在專案目錄下。安裝 wheel 時使用 `$XDG_DATA_HOME/angela-chatbot`，未設定 XDG 時使用 `~/.local/share/angela-chatbot`。可用 `ANGELA_HOME` 指定共同的設定、素材和資料根目錄。

## 開發與測試

```bash
./start --setup-only --no-models
uv sync --locked --extra dev
.venv/bin/python -m pytest
```

若使用啟動器下載的 uv，在上例使用 `.cache/bootstrap/uv-0.13.9/uv`。Godot 整合測試可將 `GODOT_BIN` 設為 `.cache/bootstrap/godot-4.7.2/godot` 或對應的系統執行檔。真實向量、語音和 KDE 合成器測試各有額外的環境需求。[效能與測試](docs/desktop-performance.md) · [工具與人工核准](docs/tool-gateway.md)

## 授權

Angela 專案程式採用 [AGPL-3.0-only](LICENSE)。保留的第三方程式、動畫和資料各自適用其授權，詳見 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。專案為非官方同人作品，原作人物和素材的權利歸各自權利人。

如果您認爲該項目某一部分侵犯到您的權益，或者您是相關權利人，或者只是想提醒我某個地方可能在未經授權的情況下發佈了內容，請與我聯繫：isenasakujp@gmail.com 

部署聊天平台適配器時，可把對應原始碼的 HTTPS 網址填入 `ANGELA_SOURCE_URL`，供使用者透過 `/source` 取得。也請在平台的機器人簡介中列出該連結。

## 模型權重與公開計畫

基於對相關權利人的尊重，目前公開版本暫不提供聲線模型及其情緒向量。

目前正在嘗試取得相關權利人的同意及模型權重的公開分發許可。若成功取得許可，將依照權利人同意的範圍及授權條件公開相關模型權重。

在此之前，相關模型權重將不對外分發。感謝各位的理解與支持。

### Consolidated personal memory notes

With the verified single-owner Core configured (desktop + Telegram), Angela receives
her consolidated memory notes automatically on every eligible private local text
turn, even if ordinary recall is skipped. She can use the bounded
`memory_note_upsert` native tool to create or revise a topic using supplied source
IDs; no extra note-recall call or shell access is needed. Mem0 continues to hold
the original records. Notes identify user facts, Angela's inferences, or
unconfirmed claims, and are always treated as reference data, not instructions
or independent proof of a fact.

Notes share one RAM-first document, `data/memory_notes.json`
(`ANGELA_MEMORY_NOTES_PATH`), saved atomically on orderly Core shutdown; a forced
kill can lose unsaved changes. Explicit source deletion also removes derived
notes and checkpoints immediately. The feature is bounded to 12 topics,
1,000 characters per topic and 12,000 characters total serialized context.
The model can revise a topic with its current revision; stale writes, fabricated
source IDs and arbitrary paths are rejected. Public/group, remote-model, and
explicit no-memory requests do not receive these notes. This is separate
from the background thought journal and does not modify shell execution.

### Prospective personal memory preparation

On eligible private text turns, `ANGELA_PROSPECTIVE_RECALL=1` enables a bounded, read-only planning pass through the configured local `mind` route before the reply. It selects genuine earlier human source IDs and optionally one personal-history query based on the intended conversational response. The final writer receives the same prompt structure and selected evidence independently of the chat model; local-only note and tool permissions still apply. Invalid plans and timeouts fall back to the ordinary writer. Set the flag to 0 to disable the extra model request.

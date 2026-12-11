# Angela

Angela 是只服務一位主人的個人助理與桌面角色。她在桌面（Godot）和各聊天平台上是同一個人：同一段對話、同一份記憶、同一個排程。

## 一鍵啟動

Linux x86-64 或 ARM64 需要 Python 3.10 以上。從原始碼目錄執行

```bash
./start
```

首次啟動會準備 uv、Python 3.12、鎖定的依賴、Godot 4.7.2、llama.cpp 和約 6.1 GB 的模型。
預設以 Qwen3-VL 對話、Qwen3-Embedding 檢索記憶、Qwen3-TTS 朗讀。本機推理使用有臨時密鑰的回環連線，結束時一併關閉。語音需要 OpenBLAS。麥克風預設關閉，開啟時會另備 Whisper，編譯需要 CMake 和 C++。

| 指令 | 用途 |
| --- | --- |
| `./start --setup-only` | 只準備執行環境和模型 |
| `./start --offline` | 安裝只用快取。已啟用的聊天平台和網路工具仍可連線 |
| `./start --no-models --headless` | 不下載權重，無畫面驗證 Godot |
| `./start --console` | 終端機對話，省去桌面與語音資源 |
| `./start --bot` | 只啟動已配置的聊天平台 |
| `./start --check` | 檢查本機設定、依賴與主人 ID |

缺少設定檔時，啟動器會從 `config.local.toml` 和 `.env.example` 建立 `config.toml` 和 `.env`。既有設定會保留。首次使用不需要平台帳號。舊版模型可透過 `ANGELA_MODEL_SOURCE=/path/to/old ./start` 複用，複製後會核對大小和 SHA-256。

### 模型與朗讀

| 目錄 | 用途 |
| --- | --- |
| `assets/characters/` | 自備 PMX、VRM、GLB 和貼圖。只追蹤 `placeholder/` 內指定的四份公開檔案 |
| `assets/animations/` | 專案的動作和姿態資料 |
| `assets/voice/` | Qwen3-TTS、聲線向量、情緒權重和選用的 Stellar 語音包 |
| `assets/models/` | 專案管理的對話與視覺模型、記憶嵌入模型、Whisper 語音辨識模型 |

在桌面開啟「朗讀」即可播放日語回覆。預設的 CPU 版 Qwen3-TTS 會隨桌面常駐，透過程序間管道接收文字，不開網路埠。第一次編譯需要 Make、GCC 和 OpenBLAS 開發檔。無法編譯時會提示原因，並改成逐句啟動。只有聊天平台的 `./start --bot` 不載入語音。

若已有 Luna 情緒包，將中性聲線 `base.bin` 和其他情緒權重放在同一目錄。支援 `happy.bin`、`sad.bin`、`angry.bin`、`surprised.bin`，每份是 1024 個小端序 float32。只有 `base.bin` 是必需的。可在 `config.toml` 設定如下，留空 `qwen_speaker` 則使用預設聲線。

```toml
[voice]
engine = "qwen"
qwen_resident = true
qwen_speaker = "assets/voice/luna-emotion-v1"
```

開啟朗讀後，輸入 `/voices` 可查看可用聲線。使用 Luna 時，核心只從已通過檢查的 Luna 聲線選擇，每則訊息分別決定語氣和強度（0 到 1），可以和角色表情不同。例如「笑著用有點難過的聲音說晚安」。模型沒有選擇時，會沿用表情對應的語氣。更換權重後，關閉再開啟朗讀即可更新清單。

### 關閉 Angela

點角色打開對話框，按右上角的「退出」並確認。這會一起停止桌面、這次啟動的聊天機器人和本機模型。「×」只會收起對話框。

也可以在啟動的終端機按一次 `Ctrl+C`，適用於桌面和 `./start --bot`。請等候程式寫完待處理記憶並釋放 Qdrant 資料庫鎖，再執行 `./start`。

### 日誌

終端機以顏色區分日誌等級和來源。用 `NO_COLOR=1 ./start` 可關閉顏色，重新導向時也會自動使用純文字。需要查閱模型收到的資料時，在本機 `config.toml` 啟用以下選項並重啟。

```toml
[logging]
api_requests = true
```

每次呼叫模型、計算 token 或查寫 Mem0 時，會顯示實際送出的完整 JSON 請求，包含工具定義、訊息、圖片和模型參數。日誌會略過 HTTP 標頭、網址查詢參數，並遮蔽常見的憑證欄位。**對話、工作筆記和工具結果可能含有私密資訊。** 分享終端機輸出或系統日誌前請先檢查內容。新安裝預設關閉請求記錄。

### 私聊

在 `[platforms].enabled` 填平台名，在 `[owner.ids]` 填你在該平台的帳號，再依 `.env.example` 填憑證。重新執行 `./start` 會安裝所需的 SDK。Webhook 平台仍需在平台端配置回呼網址。所有平台共用同一份私人對話，只接受主人的私聊。

```toml
[owner.ids]
telegram = "123456789"
slack = "TEAM_ID:USER_ID"

[platforms]
enabled = ["telegram", "slack"]
```

QQ 使用 `c2c:OPENID` 或 `dm:OPENID`。Teams 優先使用 `TENANT:OBJECT_ID`，釘釘使用 `CORP:STAFF_ID`，Messenger 使用 `PAGE:PSID`，WhatsApp 使用 `PHONE_NUMBER_ID:USER_ID`，Google Chat 使用 `APP_SCOPE:DOMAIN:users/ID`，XMPP 使用不帶裝置的 JID。

### 本機知識庫

只登記願意讓助理查閱的檔案或目錄。每個檔案上限 32 MiB。支援 UTF-8 純文字、Markdown、舊版匯出的 JSONL（`id`、`text`、`source`）及 TEI XML 正文。略過隱藏檔、符號連結和含 DTD 的 XML。

```toml
[memory.libraries.books]
path = "data/books"
```

`/knowledge 春 京都` 在本機搜尋同時含有兩個詞的段落，最多回傳四段，每段 360 字，附檔名和原文 ID 或行號。指令不呼叫模型。只有登記後才提供 `search_knowledge`。模型查閱時摘錄會進入對話和工具記錄，使用遠端模型時會傳到該服務。

### 工作與記憶

- 較長的對話可用 `send_message` 分次分享進度，再用 `respond` 回覆或 `end_turn` 安靜結束。已發送的文字會保留在對話裡。
- 普通提醒照原文送出。固定搜尋和天氣只採用你明確給出的查詢或城市，沿用工具開關。研究任務可用工具整理報告。
- 反思中尚待解答的問題可排成 `text` 任務，最多八個自主追蹤項目。每次以 `end_wake` 保存進度，可安排再訪或安靜結束。主動發話遵守安靜時段、冷卻時間及每日上限。`/mind off` 停止反思和自主追蹤，提醒和指定研究照常。
- 用 `/tasks` 列出進行中和已暫停的任務。用 `/work show ID` 查看進度和次數，或用 `/work pause ID`、`/work resume ID`、`/work cancel ID` 操作。
- 記憶來源只存訊息編號，平時不放進提示詞。`/memory` 取得記憶 ID，`/sources ID` 按需顯示同批次最多六條原話摘錄。這些是核對用的候選來源。缺少來源的舊記憶不會推測補齊。

### 心理系統

預設啟用，所有平台共用一份狀態。對話、反思和回訪會在原來的模型回合附帶更新，不需要額外推理，也不會因此增加主動訊息的配額。

| 層次 | 運作方式 |
| --- | --- |
| 核心人格 | 日語人設仍由 `angela/persona/angela.toml` 決定。動態狀態只微調語氣。 |
| 短期心境 | 喜悅、疲倦、好奇、擔憂可以並存。強度分別每 2、1、4、3 小時減半，離線時間也計入。只提示最明顯的兩種。 |
| 長期關係 | 按主人時區累計有實際交談的日期，同一天跨平台只計一次。保留最近一項溝通偏好和一段共同經歷的原話位置。 |
| 自主意圖 | 沿用 `text` 任務的目標、進度和下次回訪時間。提示只帶入最近要處理的兩項。暫停、取消或完成的事項會離開待辦提示。 |

例如你說「今後は結論を先に話して」，模型可將原句標為溝通偏好。程式只採用當次主人訊息中逐字相符、最多 48 字的摘錄。模型省略標記或改寫原句時，程式還能直接辨認少數中、日、英語的明確陳述句。這些判斷可能漏記或誤判。背景反思只能更新心境，無法替主人確認經歷。

心境和關係摘要上限為估算 128 tokens，工具欄位另計。使用遠端模型時，提示內的原話摘錄也會傳給該服務。狀態保存在現有 SQLite 資料庫，這些心理欄位不會寫入 Mem0。

- `/mind status` 查看心境、交談日數、原話來源和下一個追蹤事項。
- `/mind reset` 清空心境和關係狀態，保留對話、記憶、筆記和任務。
- `/mind off` 停止主動思考，日常對話仍會更新心理狀態。要停用心理功能，在 `config.toml` 的 `[mind]` 設定 `psychology = false` 並重新啟動。已存狀態會保留。

### 提示詞快取

聊天和背景任務共用固定的系統規則、人設及主人稱呼。工具先列共用項目，再列限主人使用的項目，最後列本輪結束工具。模型模板決定工具在提示詞裡的位置。

對話依序接上摘要、未摘要的歷史、本輪參考資料及主人原文。筆記、心境、記憶、螢幕資訊與時鐘集中在本輪的 `<context>`。這段資料不寫入聊天歷史，也不會當成主人的話交給記憶服務。同一輪的工具結果接在後面，下一輪才重新讀取即時資料。

快取由推理服務管理。首次請求、模型切換、摘要更新、可用工具或歷史裁切範圍改變，都可能減少重用量。若服務回傳 `usage.prompt_tokens_details.cached_tokens`，用 `python -m angela --verbose console` 可查看每次請求重用的 token 數及輸入總量。命中的 token 仍占用上下文視窗。

## 架構

```
聊天平台 ×14 ─┐                       ┌─ 工具：搜尋、網頁、天氣、記憶、排程
桌面 (Godot) ─┼─► Assistant（單一對話）─► AgentLoop ─┤
終端機 ───────┘        │                  ├─ 沙盒：Podman ＋ Guardian 自動複核
                       │                  └─ 看畫面（選用）
                       ├─ History（SQLite，所有平台共用一段）＋ 事件記錄（每一步模型呼叫和工具）
                       ├─ 上下文：以 token 計算，超過 70% 摺成摘要，原始紀錄可搜尋
                       ├─ 工作筆記（主人說的／她推測的）＋ Mem0 記憶（只收主人的話，持久佇列寫入）
                       └─ Mind：提醒、定時研究、反思、主動訊息、瞄一眼畫面
                              （和主人的對話共用一個推論位置，主人優先）

桌面伺服器 ─┬─ 語音：Stellar 或 qwen_tts（同一介面）、麥克風（whisper-cli，選用）
            ├─ 閒時走動
            └─ 啟動器：Wayland 透明覆蓋（原生輸入區域 ＋ KWin 置頂／視線／走路），失敗就開一般視窗
```

- **共用設定與狀態。** `config.toml` 放設定，`.env` 放密鑰和各平台選項，`data/angela.sqlite` 放所有狀態，遷移以編號 SQL 檔管理。
- **一個對話迴圈。** 所有模型走 OpenAI 相容協定與 tool calling；模型可用 `respond` 一次給出文字、表情和動作。`respond` 若和其他工具混在同一次呼叫，這次不送出，讓模型先看完工具結果。每個任務（chat／fast／memory／guardian）可設多條路線依序備援。
- **可以續跑的回合。** 每次模型呼叫、工具開始和結果都寫進事件記錄。程式中斷後，30 分鐘內的主人回合會從記錄接著跑；已經開始的有副作用的動作（執行命令、寫檔、排程、記憶）不會重做，只標成「中斷」讓模型自己確認。
- **上下文以 token 計。** 每條路線設 `context_window`（一鍵啟動預設 16k）；可設 `tokenize_url` 用伺服器的 tokenizer，否則用估算並依回報的用量校正。超過 `compact_at`（70%）時把較舊的對話分段摺成摘要存起來，原始訊息仍在資料庫，`search_history` 可以搜。最近幾輪的工具呼叫和結果會再放進下一輪。每次送出前都做最後的硬上限檢查：輸入不得超過 `context_window` 減去回覆上限（`max_output_tokens`，預設 4096，最多為視窗的四分之一）。檢查用的回覆上限和實際送出的 `max_tokens` 是同一個數字；OpenAI 的推理模型改用 `max_completion_tokens`，在路線設 `output_tokens_param`。上限只能用 `max_output_tokens` 設，寫在 `params` 裡會被拒絕。超過時依序截短舊工具結果、省略較舊的訊息、最後把過長的主人訊息留頭尾；仍放不下就不送出，直接告訴主人。
- **工具呼叫一定成對。** 工具預算用完時，最後一步只能結束回合；沒執行的呼叫和中斷的回合都會補上「未執行」或「中斷」的結果，送出前再檢查一次，所以不會出現沒有結果的 tool call。
- **舊的完整工具結果找得回來。** 結果原文存在事件庫；`search_tool_results` 用關鍵字搜尋並給出摘錄和編號，`read_full` 以每段 4000 字讀取工具結果或過長的訊息全文。截短的結果直接記著自己那筆事件的編號，就算伺服器在不同步驟或回合重複使用同一個呼叫 ID，也不會連到別筆結果。
- **記憶。** 本機預設以當前訊息搜尋 Mem0。開啟 `plan_recall` 會由 fast 模型依最近的對話規劃最多三個查詢。Mem0 只收主人自己說的話和明確的事實，經持久佇列批次寫入，失敗會重試，重啟也不會掉。她另有一份工作筆記，每條標明「主人說的」或「推測」，修改留有版本；刪除由主人用 `/notes delete` 決定。
- **任務。** 狀態有 pending、running、waiting、paused、completed、failed、cancelled。每次狀態變更都是帶條件的原子更新；取消後不會再被排程器啟動，正在撰寫的內容會立刻停止，不會送出。訊息送到才算完成；送不出去就保留草稿，1、5、15、60 分鐘後重試，之後每小時一次，滿 24 小時才算失敗，並在主人下次說話時告訴主人。
- **一個推論位置。** 本機 3090 一次只跑一個請求；主人的回合優先，背景工作（反思、研究、記憶寫入）會被中斷，之後從事件記錄接續。
- **一位主人。** 每個平台只接受 `[owner.ids]` 裡的帳號，其他人一律忽略。
- **人設保持日語，其餘提示詞用英語。** 人設在 `angela/persona/angela.toml`，回覆給主人用日語。
- **敏感話題過濾。** `qq`、`wecom`、`dingtalk`、`lark` 的訊息先經話題過濾；QQ 的回覆再經模型審核，不明確放行就不送出。
- **語音（選用）。** `[voice] engine` 選 `stellar` 或 `qwen`，桌面的「朗讀」打開後逐句合成、邊合成邊播放，嘴型跟著音量動。`microphone = true` 時桌面出現麥克風，講話會打斷她正在準備的回覆。
- **螢幕感知（選用）。** `[perception] enabled = true` 後，你請她看畫面時她會截圖交給 vision 路線描述；`watch_minutes` 大於 0 時她會定時瞄一眼，只留一兩句文字筆記放進下一輪的背景，截圖用完即刪。`/screen off` 隨時關掉並清掉筆記。
- **桌面。** 在 Wayland 上是透明覆蓋：只有她身體的像素接收滑鼠；KDE 上還會置頂、眼睛跟著游標、閒時左右走幾步。其他環境或原生擴充編譯失敗時改開一般視窗。角色可用原版 Angela PMX（直接從原資料夾載入）、GLB 或 VRM。
- **沙盒。** Angela 可以執行命令和寫檔，全部在無網路、無權限的 rootless Podman 容器裡，只有 `/workspace` 會保留。每個動作先由 Guardian（Codex 的審核政策）評估，放行才執行；被拒或審核失敗時交給主人用 `/approve` 或 `/deny` 決定，桌面會跳出確認視窗。

## 目錄

```
angela/
  config.py  domain.py  app.py  __main__.py  migrate.py
  infra/          資料庫、遷移、時間、日誌、推論位置
  llm/            OpenAI 相容客戶端與路線備援
  local/          執行環境、模型下載與本機服務
  memory/         Mem0、工作筆記、記憶寫入佇列
  persona/        人設資料檔
  conversation/   Assistant、AgentLoop、事件記錄、上下文、記憶檢索規劃、提示詞、指令、安全過濾、投遞
  tools/          搜尋、網頁、天氣、記憶、排程
  sandbox/        Podman、Guardian、待確認操作
  mind/           排程、反思、心境與關係
  voice/          TTS 引擎（Stellar、qwen_tts）、語音辨識、逐句切分
  perception/     截圖與畫面描述
  surfaces/       console、desktop（WebSocket、語音、Godot 啟動器、KWin 腳本）、platforms（14 個平台）
desktop/          Godot 專案
tests/
```

## 手動配置外部模型

需要 Python 3.12 或 3.13。

```bash
uv venv -p 3.12
uv pip install -e ".[telegram]"      # 依需要加 qq、discord、slack…
.venv/bin/angela setup               # 建立 config.toml、.env 和 data/
# 編輯 config.toml：模型路線、[owner.ids]、要啟用的平台
# 編輯 .env：API 金鑰和平台憑證
.venv/bin/angela check
.venv/bin/angela run                 # 只跑聊天平台
.venv/bin/angela console             # 同時在終端機聊天
.venv/bin/angela desktop             # 同時開啟桌面角色（需要 Godot 4.7.2）
```

桌面覆蓋模式需要 C++17 編譯器和 `libwayland-dev`，KDE 的 KWin 功能還需要 `uv pip install -e ".[desktop]"`。畫面縮圖需要 `".[perception]"`。

開啟沙盒：在 `config.toml` 設 `[sandbox] enabled = true`，安裝 rootless Podman，再執行一次 `angela setup` 下載映像。

## 指令

在任何平台輸入：`/help`、`/clear`、`/memory [關鍵字]`、`/forget <ID>`、`/notes`、`/notes delete <ID>`、`/tasks`、`/cancel <ID>`、`/approvals`、`/approve <ID>`、`/deny <ID>`、`/mind on|off|status|reset`、`/screen on|off`、`/status`。

## 從舊版搬資料

先停掉 Angela，再指向舊版的資料夾（裡面有 `data/recent_context.sqlite`）：

```bash
.venv/bin/angela migrate /path/to/old/angela_bot --dry-run   # 只數會搬多少
.venv/bin/angela migrate /path/to/old/angela_bot
```

先設定主人 ID。遷移會保留本機預設桌面與符合主人 ID 的私人對話、任務進度、暫停狀態及週期，並將主人原話加入記憶佇列。已清除或要求忘記的對話、過期的單次提醒、舊記憶庫及私人筆記會略過。執行前會備份到 `data/backups/`。重跑不會重複匯入。若已有較新的對話，只搬排程。

## 開發

```bash
uv sync --locked --extra dev
.venv/bin/ruff check angela tests
.venv/bin/python -m pytest -q
```

CI 分別測試核心和全部選用依賴。

對真實模型的端到端測試平常會跳過，要跑時指定伺服器：

```bash
ANGELA_E2E_BASE_URL=http://127.0.0.1:8080/v1 ANGELA_E2E_CONTEXT=131072 \
ANGELA_E2E_TOKENIZE_URL=http://127.0.0.1:8080/tokenize \
.venv/bin/python -m pytest -m e2e tests/e2e
```

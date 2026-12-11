# Angela

Angela 是只服務一位主人的個人助理與桌面角色。她在桌面（Godot）和各聊天平台上是同一個人：同一段對話、同一份記憶、同一個排程。

> 這是 `rewrite/v2` 分支：從空目錄完全重構。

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

- **一個行程、一個設定檔、一個資料庫。** `config.toml` 放設定，`.env` 放密鑰和各平台選項，`data/angela.sqlite` 放所有狀態，遷移以編號 SQL 檔管理。
- **一個對話迴圈。** 所有模型走 OpenAI 相容協定與 tool calling；模型最後呼叫 `respond`，一次給出文字、表情和動作。`respond` 若和其他工具混在同一次呼叫，這次不送出，讓模型先看完工具結果。每個任務（chat／fast／memory／guardian）可設多條路線依序備援。
- **可以續跑的回合。** 每次模型呼叫、工具開始和結果都寫進事件記錄。程式中斷後，30 分鐘內的主人回合會從記錄接著跑；已經開始的有副作用的動作（執行命令、寫檔、排程、記憶）不會重做，只標成「中斷」讓模型自己確認。
- **上下文以 token 計。** 每條路線設 `context_window`（本機 128k）；可設 `tokenize_url` 用伺服器的 tokenizer，否則用估算並依回報的用量校正。超過 `compact_at`（70%）時把較舊的對話分段摺成摘要存起來，原始訊息仍在資料庫，`search_history` 可以搜。最近幾輪的工具呼叫和結果會再放進下一輪。每次送出前都做最後的硬上限檢查：輸入不得超過 `context_window` 減去回覆上限（`max_output_tokens`，預設 4096，最多為視窗的四分之一）。檢查用的回覆上限和實際送出的 `max_tokens` 是同一個數字；OpenAI 的推理模型改用 `max_completion_tokens`，在路線設 `output_tokens_param`。上限只能用 `max_output_tokens` 設，寫在 `params` 裡會被拒絕。超過時依序截短舊工具結果、省略較舊的訊息、最後把過長的主人訊息留頭尾；仍放不下就不送出，直接告訴主人。
- **工具呼叫一定成對。** 工具預算用完時，最後一步只能回覆主人；沒執行的呼叫和中斷的回合都會補上「未執行」或「中斷」的結果，送出前再檢查一次，所以不會出現沒有結果的 tool call。
- **舊的完整工具結果找得回來。** 結果原文存在事件庫；`search_tool_results` 用關鍵字搜尋並給出摘錄和編號，`read_full` 以每段 4000 字讀取工具結果或過長的訊息全文。截短的結果直接記著自己那筆事件的編號，就算伺服器在不同步驟或回合重複使用同一個呼叫 ID，也不會連到別筆結果。
- **記憶。** 回覆前由 fast 模型依最近的對話規劃最多三個查詢去找 Mem0。Mem0 只收主人自己說的話和明確的事實，經持久佇列批次寫入，失敗會重試，重啟也不會掉。她另有一份工作筆記，每條標明「主人說的」或「推測」，修改留有版本；刪除由主人用 `/notes delete` 決定。
- **任務。** 狀態有 pending、running、waiting、completed、failed、cancelled。每次狀態變更都是帶條件的原子更新；取消後不會再被排程器啟動，正在撰寫的內容會立刻停止，不會送出。訊息送到才算完成；送不出去就保留草稿，1、5、15、60 分鐘後重試，之後每小時一次，滿 24 小時才算失敗，並在主人下次說話時告訴主人。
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
  memory/         Mem0、工作筆記、記憶寫入佇列
  persona/        人設資料檔
  conversation/   Assistant、AgentLoop、事件記錄、上下文、記憶檢索規劃、提示詞、指令、安全過濾、投遞
  tools/          搜尋、網頁、天氣、記憶、排程
  sandbox/        Podman、Guardian、待確認操作
  mind/           排程器與反思
  voice/          TTS 引擎（Stellar、qwen_tts）、語音辨識、逐句切分
  perception/     截圖與畫面描述
  surfaces/       console、desktop（WebSocket、語音、Godot 啟動器、KWin 腳本）、platforms（14 個平台）
desktop/          Godot 專案
tests/
```

## 開始使用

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

在任何平台輸入：`/help`、`/clear`、`/memory [關鍵字]`、`/forget <ID>`、`/notes`、`/notes delete <ID>`、`/tasks`、`/cancel <ID>`、`/approvals`、`/approve <ID>`、`/deny <ID>`、`/mind on|off`、`/screen on|off`、`/status`。

## 從舊版搬資料

先停掉 Angela，再指向舊版的資料夾（裡面有 `data/recent_context.sqlite`）：

```bash
.venv/bin/angela migrate /path/to/old/angela_bot --dry-run   # 只數會搬多少
.venv/bin/angela migrate /path/to/old/angela_bot
```

會搬：主人的對話（保留原本時間）、還有效的排程（未到時間的提醒、定時研究），並把主人說過的每句話排進 Mem0 佇列，讓記憶從主人自己的話重建。不搬：舊版清掉或要求忘記的對話、已過時間的提醒（會列出來）、暫停的排程、舊的記憶庫和她的內部筆記。開始前先把資料庫備份到 `data/backups/`；重跑不會重複匯入。新資料庫已經有較新的對話時，對話不搬，只搬排程。

## 開發

```bash
uv pip install -e ".[dev,telegram]"
.venv/bin/ruff check angela tests
.venv/bin/python -m pytest -q
```

CI 跑兩組：只裝核心，和裝上 telegram、desktop、perception。

對真實模型的端到端測試平常會跳過，要跑時指定伺服器：

```bash
ANGELA_E2E_BASE_URL=http://127.0.0.1:8080/v1 ANGELA_E2E_CONTEXT=131072 \
ANGELA_E2E_TOKENIZE_URL=http://127.0.0.1:8080/tokenize \
.venv/bin/python -m pytest -m e2e tests/e2e
```

# Angela

Angela 是只服務一位主人的個人助理與桌面角色。她在桌面（Godot）和各聊天平台上是同一個人：同一段對話、同一份記憶、同一個排程。

> 這是 `rewrite/v2` 分支：從空目錄完全重構。語音、螢幕感知和桌面 UI 整理屬於下一階段，見文末。

## 架構

```
聊天平台 ×14 ─┐                       ┌─ 工具：搜尋、網頁、天氣、記憶、排程
桌面 (Godot) ─┼─► Assistant（單一對話）─► AgentLoop ─┤
終端機 ───────┘        │                  └─ 沙盒：Podman ＋ Guardian 自動複核
                       ├─ History（SQLite，所有平台共用一段）
                       ├─ Mem0 記憶（內嵌 Qdrant）
                       └─ Mind：提醒、定時研究、反思與主動訊息
```

- **一個行程、一個設定檔、一個資料庫。** `config.toml` 放設定，`.env` 放密鑰和各平台選項，`data/angela.sqlite` 放所有狀態，遷移以編號 SQL 檔管理。
- **一個對話迴圈。** 所有模型走 OpenAI 相容協定與 tool calling；模型最後呼叫 `respond`，一次給出文字、表情和動作。每個任務（chat／fast／memory／guardian）可設多條路線依序備援。
- **一位主人。** 每個平台只接受 `[owner.ids]` 裡的帳號，其他人一律忽略。
- **人設保持日語，其餘提示詞用英語。** 人設在 `angela/persona/angela.toml`，回覆給主人用日語。
- **敏感話題過濾。** `qq`、`wecom`、`dingtalk`、`lark` 的訊息先經話題過濾；QQ 的回覆再經模型審核，不明確放行就不送出。
- **沙盒。** Angela 可以執行命令和寫檔，全部在無網路、無權限的 rootless Podman 容器裡，只有 `/workspace` 會保留。每個動作先由 Guardian（Codex 的審核政策）評估，放行才執行；被拒或審核失敗時交給主人用 `/approve` 或 `/deny` 決定，桌面會跳出確認視窗。

## 目錄

```
angela/
  config.py  domain.py  app.py  __main__.py
  infra/          資料庫、遷移、時間、日誌
  llm/            OpenAI 相容客戶端與路線備援
  memory/         Mem0
  persona/        人設資料檔
  conversation/   Assistant、AgentLoop、提示詞、指令、安全過濾、主動訊息投遞
  tools/          搜尋、網頁、天氣、記憶、排程
  sandbox/        Podman、Guardian、待確認操作
  mind/           排程器與反思
  surfaces/       console、desktop（WebSocket ＋ Godot 啟動器）、platforms（14 個平台）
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
.venv/bin/angela desktop             # 同時開啟桌面角色（需要 Godot 4）
```

開啟沙盒：在 `config.toml` 設 `[sandbox] enabled = true`，安裝 rootless Podman，再執行一次 `angela setup` 下載映像。

## 指令

在任何平台輸入：`/help`、`/clear`、`/memory [關鍵字]`、`/forget <ID>`、`/tasks`、`/cancel <ID>`、`/approvals`、`/approve <ID>`、`/deny <ID>`、`/mind on|off`、`/status`。

## 開發

```bash
uv pip install -e ".[dev,telegram]"
.venv/bin/ruff check angela tests
.venv/bin/python -m pytest -q
```

## 下一階段

- 語音：Stellar 與 qwen_tts 共用一個 TTS 介面，麥克風作為選用功能。
- 螢幕感知與自主行走，作為選用模組。
- 桌面：KDE Wayland 透明覆蓋模式與 KWin 通道（目前先開一般視窗），移除舊選單和 PMX 載入，改為離線轉成 GLB／VRM。
- 舊資料遷移（之後再處理，必要時手動）。

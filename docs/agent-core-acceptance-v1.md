# Agent Core 第一版：離線驗收與 RTX 3090 實機檢查

本分支提供 **實機驗收候選**，不是原分支的替代或正式發行。自建 Python
Core 是唯一對話與會話狀態的責任方，DeepSeek Harness 與 OpenHands 僅作為設計參照。
現有文字、記憶與明確授權的工作接口沿用原本邊界；新版本不增加執行權限。

## 離線驗收

在乾淨的 clone 中：

```bash
uv sync --locked --extra dev --python 3.12
.venv/bin/python -m pytest -o addopts='' -q tests/mind \
  tests/chatbot/test_telegram_clear_ordering.py \
  tests/chatbot/test_telegram_test_invite.py \
  tests/chatbot/test_telegram_initiative.py \
  tests/chatbot/test_platform_launcher.py \
  tests/integration/test_mem0_memory.py \
  tests/integration/test_desktop_reply_language.py \
  tests/integration/test_desktop_character.py \
  tests/integration/test_desktop_personal_memory.py \
  tests/chatbot/test_reply_paragraph_delivery.py \
  tests/chatbot/test_delivery_persistence.py
```

測試涉及實際 Python adapter、固定或模擬推論、本機 Mem0 lexical 和 SQLite，不向
Telegram 發送訊息，不需要 GPU。跳過項不算通過。Godot 視窗、真實語音模型、
Qwen4 tool calling、64K 的實際 tokenizer 與 VRAM 消耗仍需實機檢查。

## 先在獨立目錄驗收

不要把候選分支合併到原本使用中的分支。先停止舊 Telegram Bot，
避免兩個長輪詢程序競爭；原本私有資料留在原目錄。

```bash
git clone --branch research/agent-first-core --single-branch \
  https://github.com/takanashi-tetsuya/angela_bot.git angela-first-test
cd angela-first-test
cp -n .env.example .env
cp -n config.example.toml config.toml
cp -n services/core/chatbot/config/qwen4_loopback.example.toml qwen4.local.toml
curl -fsS http://127.0.0.1:8080/v1/models
```

用上面回傳的模型 ID 填寫 `qwen4.local.toml` 中各 engine 的 `model`。
將 `config.toml` 的 `[models]` 改成：

```toml
[models]
mode = "configured"
profile = "qwen4.local.toml"
```

先確認 llama-server 已以 65536 context 和支援 tool calling 的聊天模板正常運行。
在新的 `.env` 內保持以下配置：

```dotenv
WORKING_MEMORY_WINDOW=512
ANGELA_CONTEXT_TOKENS=65536
ANGELA_COMPACT_AT=0.70
ANGELA_CONTEXT_COMPACTION=1
ANGELA_NATIVE_MEMORY_TOOL=1
ANGELA_PROSPECTIVE_RECALL=1
```

若要驗收 Telegram，在新配置填入同一主人的數字 ID、白名單和
`TELEGRAM_BOT_TOKEN`，而不是將 token 寫進 `bot_token_env`。
完整欄位見 [部署配置](deployment.md)。

```bash
# 已啟用 Telegram 才需要這項預檢
./start --bot --check
./start --no-models --real
```

`--no-models` 使用既有模型與媒體，不會幫你開始新的 llama-server。
若新目錄缺少角色或語音媒體，先測文字路徑，之後依 README 的合法資產配置備妥。
不要為了驗收而刪除舊對話或重建原索引。

## 實機驗收矩陣

1. **前景對話**：Angela 從桌面正常回覆日語。從 Telegram 問上一輪內容，應續接同一段對話。
2. **長期記憶**：告訴她「我讀語言學校主要是為了簽證」，再過數輪話題後詢問，
   檢查是否查詢到正確來源，避免重複追問已知理由。
3. **原生工具**：詢問已公開出版的作者或書名，檢查回答是否依據真正查詢結果；
   問「剛才使用了哪些工具？」或輸入 `/memory_evidence` 查看上一輪已送達回覆的工具狀態。
4. **重啟**：先正常停止再啟動，確認近期視窗續接；另使用測試資料做非正常終止，
   確認恢復已確認送達而非未送達的回答。
5. **跨端命令**：桌面正在生成時在 Telegram 輸入 `/clear`，
   清除須在前一輪完成後生效，並保留長期記憶。
6. **待辦**：確認 `/goals list` 顯示本人文字待辦和角色原有未完成反思；
   設一個 `/work remind 5 測試提醒`，重啟後檢查狀態及通知條件。
7. **64K 壓縮**：使用測試對話填充到接近壓縮門檻，確認仍保留最新原文、歷史來源，
   並在本機實際觀察模型請求及 VRAM 不溢出。估算 token 不等於 Qwen tokenizer。
8. **桌面與語音**：檢查角色渲染、動作和現有日語語音，不能把離線 Python adapter
   測試當成 Godot 或 RTX 3090 的驗收結果。

任何一項不通過，記下確切症狀與不含憑證的介面日誌；原分支和原資料不要覆寫。

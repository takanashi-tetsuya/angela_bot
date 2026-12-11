# 啟動、配置與記憶遷移

在 `ANGELA_HOME` 下使用 `config.toml` 儲存設定、`.env` 儲存憑證。可從根目錄的 `config.example.toml` 和 `.env.example` 開始。原始碼模式預設把倉庫當作 `ANGELA_HOME`。設定中的相對檔案路徑以該目錄為基準。

`[models]` 選擇本機推理或模型設定檔，`[platforms.<名稱>]` 設定平台，`[memory]` 設定本機嵌入方式及文件庫，`[voice]` 設定語音。平台憑證以 `bot_token_env`、`client_secret_env` 等欄位引用程序環境或根 `.env` 裡的名稱。沒有 `config.toml` 的舊工作副本仍能讀取原來的設定。

```bash
./start --offline --setup-only
./start --bot --check
./start --bot
```

`--offline` 限定安裝步驟使用本機，並在缺件時列出預期位置。平台程序使用其平台連線。安裝器只為已啟用的額外平台同步對應 Python 套件。Godot、推理器和公開權重共用一份版本及校驗清單。 [安裝資產清單](../packages/protocol/bootstrap_assets.py)

## 模型路由與供應商

在 `config.toml` 中選擇模型配置，再於 `.env` 填入 `OPENAI_API_KEY`：

```toml
[models]
mode = "configured"
profile = "config/openai.toml"
```

內建配置使用 OpenAI 的 Chat Completions API，先呼叫 `gpt-5.4`，可重試的呼叫失敗時改用 `gpt-5.4-mini`。兩者共用同一個金鑰；沒有第三個供應商。未單獨配置的生成任務（例如 `chat_fast`、`vision`）沿用 `runtime.default_generation_task`，本機記憶嵌入不受影響。模型明確拒絕或回傳了非預期的模型，不會觸發重試或備援。

自訂時，把 [內建配置](../services/core/chatbot/config/openai.toml) 複製到 `ANGELA_HOME/models.local.toml`，將 `profile` 改為 `"models.local.toml"`。新增 OpenAI 相容服務不必改程式：在同一份模型 TOML 添加供應商，再把路由加入現有的 `[[engines.chat]]` 清單（順序即優先順序）。

```toml
[providers.my_gateway]
protocol = "openai"                     # OpenAI 相容的 /chat/completions
base_url = "https://gateway.example/v1"
api_key_env = "MY_GATEWAY_API_KEY"        # 變數名稱；值只放在 .env
accepts_images = false

[[engines.chat]]
provider = "my_gateway"
model = "replace-with-provider-model-id"
timeout_seconds = 25
temperature = 0.2
max_tokens = 1600
# extra_body = { vendor_option = true }
```

生成參數的覆寫順序為 `[defaults]` → `[providers.<名稱>]` → `[task_defaults.<任務>]` → 單條路由；可配置輸出 token 上限、推理強度、取樣參數及個別逾時。OpenAI 官方 GPT-5.4 路由會把 `max_tokens` 轉成 API 的 `max_completion_tokens`。供應商特有的 JSON 參數可放入 `extra_body`。Base URL 與金鑰變數只在供應商表設定，不會由其他供應商繼承。遠端須使用 HTTPS；無需認證的本機 OpenAI 相容端點可使用 loopback HTTP 並省略 `api_key_env`。缺少金鑰的供應商會略過；若無可用路由，預檢會指出缺少哪些環境變數。

舊版不使用 `[providers]` 的模型設定檔仍可載入；新配置請勿把金鑰寫入 TOML。非 OpenAI 相容的 API 需要對應的傳輸協議。填好金鑰後可用 `./start --bot --check` 驗證配置，無須發送模型請求。

## 舊配置

```bash
.venv/bin/python -m scripts.migrate_config --output config.migrated.toml
```

此指令根據舊 `.env` 和本機語音設定產生配置草稿。憑證只列出環境變數名稱。檢查草稿和原本的私有設定後，將憑證放到根 `.env`，再將草稿命名為 `config.toml`。啟用後用 `./start --bot --check` 驗證。遷移指令會拒絕覆寫既有檔案。

## Mem0 本機記憶

正式對話使用 `third_party/mem0` 的 Mem0 OSS 和本機 Qdrant。預設用 `lexical` 文字向量，首次啟動只需要 Python 依賴。已經在本機部署 BGE-M3 可將 `[memory].embedding` 改為 `"bge-m3"`，透過 `SENNMEM_LLAMA_SERVER` 指定 `llama-server`，模型預設在 `data/models/bge-m3/bge-m3-FP16.gguf`。嵌入方式與索引格式綁定。更換方式時，先停止同一記憶區的程序，備份旁邊的 `mem0/` 索引目錄，再從原來源帳本重建。

現存的 `dialog.sqlite` 繼續保存使用者原話、偏好、撤回和原送達綁定。Mem0 以原來源 ID 和受眾範圍建立索引。同一來源重試時沿用原記錄，舊來源在該會話首次查詢時補入。Mem0 使用 `infer=False` 儲存有來源的原文，聊天模型的回答不會成為使用者的記憶。`/forget_episode` 同時處理來源帳本與 Mem0 索引。送達帳本和平台各自保存的聊天記錄按原用途保留。

## 匯出舊文件庫

```bash
.venv/bin/python -m scripts.migrate_config --export-knowledge data/sennmem/release \
  --output data/libraries/sennmem.jsonl
```

匯出器以唯讀方式開啟發佈的 SQLite，保留來源文字、來源 ID 與引用。於 `config.toml` 登記匯出檔案和有權讀取它的帳號。原有 SENNMEM 圖關聯和獨立 TEI 工具留在原庫；Mem0 使用匯出的文件進行向量召回。新增大型庫後，第一次查詢會建立本機索引。

```toml
[memory.libraries.sennmem]
path = "data/libraries/sennmem.jsonl"
readers = ["desktop:local"]
```

配置可讀的文件庫後，已驗證私聊中的 `search_knowledge` 工具可主動檢索
原文摘錄和來源標籤。沒有配置文件庫時不會提供這個工具。

## 獨立的本機文字與視覺模型（研究分支）

角色背景推論不再建立或借用 Qwen3-VL 子程序。它讀取與聊天共用的
模型設定檔，優先選擇 `[engines.mind]`，沒有該路由才選擇 `[engines.chat_fast]`。
為保護角色的本機筆記，背景文字端只接受指定的 HTTP loopback /v1 路由
（例如 127.0.0.1 或 ::1），不會回退到雲端模型、視覺模型或 CLI。
既有角色記憶、配額、前景中斷、語音及授權仍沿用原規則。
未配置本機文字路由或它離線時，背景推論不可用。

例如 Qwen4 已經透過另一個進程監聽 127.0.0.1:8080，
將 `config.toml` 的 `[models]` 設為 `mode = "configured"`、
`profile = "qwen4.local.toml"`。在該 profile 的既有 `[defaults]`、
`[engines.chat]` 與 `[engines.chat_fast]` 之外可增加：

```toml
[engines.mind]
model = "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M"
```

其中 `[defaults]` 須指定 `provider = "openai"`、
`base_url = "http://127.0.0.1:8080/v1"`、`accepts_images = false`
以及本機服務需要的 API key 設定；這是舊配置範例，`api_key = "local"` 並非真實金鑰。
若使用新的 `[providers]` 配置，請為本機端點新增供應商，並於
`[engines.mind]` 指定該供應商。這能讓前景對話走遠端，而背景筆記仍只走原本的本機端點。
實際模型 ID 以本機 `/v1/models` 回應為準。背景推論使用有限大小的 JSON
schema 回應，不發送任何工具或圖片，且 Qwen4 這條路由關閉文字思考輸出。

```bash
./start --no-models --real           # 只使用已配置模型及已安裝的媒體
./start --no-vision-models --real    # 允許語音安裝，但不下載視覺模型
./start --setup-only --vision-only   # 日後確實需要視覺才單獨安裝
```

視覺模型仍由畫面分享工作階段管理：只有獲准開啟分享並需要分析時，
才會啟動其子程序；暫停、撤回或斷開時關閉。若已有相容的 llama-server，
可在 `.env` 設置 `ANGELA_VISION_SERVER=/absolute/path/to/llama-server`，
免去下載另一份執行檔。安裝不等於啟動；這些選項只控制媒體安裝步驟。

## 持久個人 Core 配置

已運行自己的 llama-server 時，可複製本機文字模型範例：

```bash
cp -n .env.example .env
cp -n config.example.toml config.toml
cp -n services/core/chatbot/config/qwen4_loopback.example.toml qwen4.local.toml
curl -fsS http://127.0.0.1:8080/v1/models
```

不要覆蓋現有私有配置；將模型檔中的 model 欄位換成上面 API 回傳的實際 ID。
在 config.toml 的 [models] 區塊設 `mode = "configured"` 和
`profile = "qwen4.local.toml"`。在 .env 填寫 Telegram Bot Token
與 `ANGELA_TELEGRAM_MIND_USER_ID`，在 config.toml 啟用 Telegram、
保留 whitelist_enabled = true 並填入相同數字 ID 的 allowed_users。
`bot_token_env` 必須是變數名稱 `TELEGRAM_BOT_TOKEN`，不能是實際 Token。
`WORKING_MEMORY_WINDOW=512` 控制原始近期訊息上限。`ANGELA_CONTEXT_TOKENS=131072` 和
`ANGELA_COMPACT_AT=1.0` 控制自動上下文壓縮。使用外部模型時，把預算設定在伺服器單一對話可用的上下文以內。

一般桌寵模式維持 `./start --no-models`。若想常駐，見
[個人助理 Core](personal-assistant.md) 的 systemd 指令及 `--attach-core`。

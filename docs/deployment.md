# 啟動、配置與記憶遷移

在 `ANGELA_HOME` 下使用 `config.toml` 儲存設定、`.env` 儲存憑證。可從根目錄的 `config.example.toml` 和 `.env.example` 開始。原始碼模式預設把倉庫當作 `ANGELA_HOME`。設定中的相對檔案路徑以該目錄為基準。

`[models]` 選擇本機推理或模型設定檔，`[platforms.<名稱>]` 設定平台，`[memory]` 設定本機嵌入方式及文件庫，`[voice]` 設定語音。平台憑證以 `bot_token_env`、`client_secret_env` 等欄位引用程序環境或根 `.env` 裡的名稱。沒有 `config.toml` 的舊工作副本仍能讀取原來的設定。

```bash
./start --offline --setup-only
./start --bot --check
./start --bot
```

`--offline` 限定安裝步驟使用本機，並在缺件時列出預期位置。平台程序使用其平台連線。安裝器只為已啟用的額外平台同步對應 Python 套件。Godot、推理器和公開權重共用一份版本及校驗清單。 [安裝資產清單](../packages/protocol/bootstrap_assets.py)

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

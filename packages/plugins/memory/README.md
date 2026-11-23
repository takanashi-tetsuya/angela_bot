# SENNMEM 記憶插件

聊天服務使用 `packages.plugins.memory.create_memory_backend(project_root)`。同一個插件提供私人對話回憶、授權知識庫檢索，以及送達後寫入。公用請求與回傳型別位於 `packages.protocol.contracts`。

## 查詢怎麼走

1. `backend.py` 根據已認證的平台身分、房間與知識庫權限選擇可讀來源。私人事件的授權金鑰包含平台、使用者與受眾。知識庫可以進一步限制可讀區段。
2. 知識庫直接開啟已發布的圖。對話則從該受眾的 SQLite 事件及其更正紀錄建立本次查詢的圖。說話者、主題與日期構成索引線索，原句及其來源 ID 是事件證據。
3. `src/sennmem/pq16.py` 用 BGE-M3 編碼問題與 L1 定義。在 16 個子空間中比較量化後的距離，選出探索的起始節點。`exploration.py` 探索 L1 關係，經硬連接找到 L2，再由 `dag_diffusion.py` 沿 Concept 與 Episode 的 Association 傳播激活值。
4. 對話回憶依來源、日期、說話者、撤回與有效版本篩選圖上的證據。遺忘會移除相應來源。每次查詢重建該受眾投影，避免保留其舊圖。

## 使用原生記憶庫

以下指令從專案根目錄執行，使用已安裝的 BGE-M3。

```bash
python -m packages.plugins.memory import --db /tmp/example-memory.sqlite --input packages/plugins/memory/examples/two_layer_memory.json
python -m packages.plugins.memory query --db /tmp/example-memory.sqlite --question '領取樣本的是誰？' --output /tmp/example-recall.json
python -m packages.plugins.memory stats --db /tmp/example-memory.sqlite
```

原生 SQLite 的匯入接受完整的六組圖記錄。查詢結果的 `seeds`、`hardlinks` 和 `episodes` 分別記錄初始節點、跨層連接及回傳事件。發布庫另帶來源目錄與版本校驗，可直接唯讀查詢。

```bash
python -m packages.plugins.memory prepare-pq16 --release data/sennmem/release
python -m packages.plugins.memory query --db data/sennmem/release --question '阿羅娜和老師是如何相遇的？' --top-k 3 --output /tmp/sennmem-release-recall.json
```

發布庫查詢會重用對應版本的 PQ16 索引。`evidence` 列出事件與來源，`trace` 記錄相同的 L1 種子、硬連接和 L2 擴散，`snapshot_version` 標示資料快照。將原生 SQLite 或已發布資料夾安裝到新位置，可執行 `python -m packages.plugins.memory install-snapshot --source PATH --target NEW_PATH`。

已提交的 L1 更新會在查詢時與已發布版本比對。當查詢獲准讀取整個發布庫時，節點 ID、定義和別名均相同的節點直接使用原有 PQ 編碼，新增及變更的定義只在該次查詢內編碼。限制來源區段的查詢只對可見節點建立索引。

`import-corpus` 處理 TEI 語料並建立 L2 與 L1。`publish-l2`、`initialize-l1` 和 `publish-workflow` 提供分階段的入口。語料抽取、審核與啟用的模型探索會使用運行者指定的模型服務。各命令使用 `--help` 顯示輸入、工作目錄、版本與輸出參數。

## 設定與資料

- `SENNMEM_DOMAINS_CONFIG` 指向命名庫與讀取權限的 TOML。範本為 `config/memory_domains.example.toml`，其中資料路徑相對於該設定檔。
- 私有模型設定可由 `config/model_config.example.toml` 建立。語料匯入、發布和 L1 建構命令依序採用明確的 `--model-config`、環境變數或應用目錄 `.env` 中的 `SENNMEM_MODEL_CONFIG`、應用目錄內的 `packages/plugins/memory/config/model_config.toml`。舊版的 `plugins/memory/config/model_config.toml` 仍可使用。環境設定中的相對路徑以應用目錄為準，命令列的相對路徑以目前工作目錄為準。固定關係探索可用 `SENNMEM_MEMORY_MODE=baseline`。
- 預設私人事件庫位於專案的 `data/sennmem-dialog/dialog.sqlite`。知識庫可使用原生 SQLite 或包含 `manifest.json`、`memory.sqlite`、`catalog.sqlite` 的發布資料夾。資料、模型和快取的安裝位置見專案 README。

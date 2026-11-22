# Angela chatbot

Angela 提供 Telegram、QQ 和本機 console。聊天服務透過兩個插件取得長期記憶與角色心理狀態。記憶入口使用本地 BGE-M3 和 PQ16 選擇 L1 初始節點，沿 L1 的探索邊與硬連接進入 L2，最後由 Concept、Episode、Association 圖取回有來源的對話或劇情證據。

## 啟動

在專案根目錄執行下列任一入口。本機工作副本已配好 Python 3.12 環境、BGE-M3 權重和知識庫。

```bash
.venv/bin/angela-console
.venv/bin/angela-bot
```

Console 可以用 `/identity` 確認身分，用 `/memory_status` 查看可用知識庫。平台啟動器依 `ENABLE_TELEGRAM`、`ENABLE_QQ` 等設定啟動對應的適配器。聊天模型沿用 `chatbot/config/openai_tiered.toml`，也可用 `MODEL_CONFIG_PATH` 指定其他設定檔。

## 模組

| 位置 | 職責 |
| --- | --- |
| `chatbot/` | 平台與 console、使用者身分驗證、對話協調、模型回覆、送達帳本與重啟恢復。插件在 `composition.py` 組裝。 |
| `plugin_api/` | 共用的平台身分、記憶請求與結果、時限及送達識別。 |
| `plugins/memory/` | 私人事件的授權、撤回、遺忘，L1 入口選擇、圖探索、L2 關聯擴散，及原生圖的匯入和發布。 |
| `plugins/psychology/` | 根據當回合可見證據規劃角色反應。確認送達後，將核准的角色狀態寫入 SQLite。 |
| `data/` | 這台機器的模型、發布庫、衍生索引與私人執行狀態。 |

調整回覆流程從 `chatbot/chat_service.py` 的 `ConversationCoordinator.handle` 開始。適配器、檢索、心理指引、生成、審核和送達後提交各自有對應模組。記憶插件的資料契約、匯入與查詢入口見[記憶插件說明](plugins/memory/README.md)。

## 使用記憶庫

此工作副本的 `data/sennmem/release/` 保留原有的雙層劇情庫，內含 52,013 個 L1 節點與 52,013 條硬連接。發布清單標記為部分語料，共有 11,018 個 L2 Episode。私人對話從 `data/sennmem-dialog/dialog.sqlite` 中該身分和受眾可讀的事件建立查詢視圖。私人視圖僅在記憶體內量化。

```bash
.venv/bin/sennmem prepare-pq16 --release data/sennmem/release
.venv/bin/sennmem query --db data/sennmem/release --question '誰在尋找記憶？' --output /tmp/angela-recall.json
```

BGE-M3 的 dense embedding 為 1,024 維。索引將向量分成 16 個子空間，每個子空間儲存一個 8-bit 代碼。查詢對每個子空間的中心計算距離，再加總選出最接近的 L1 節點。已發布圖的索引位於 `data/sennmem/pq16/`，首次建立後可跨程序重用。索引綁定可見節點的定義、別名及模型指紋。已發布圖上後續核准的 L1 變更會重用既有節點代碼，只為新增與修改的定義計算向量。[BGE-M3 模型說明](https://huggingface.co/BAAI/bge-m3) · [Faiss PQ16 規格](https://github.com/facebookresearch/faiss/wiki/The-index-factory)

## 在新機器安裝

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
cp .env.example .env
```

Telegram 和 QQ 包含在基本安裝中。其他平台可安裝 `.[adapters]`。在 `.env` 填入啟用平台和回覆模型所需的憑證。程序環境的優先級最高，其次為 `chatbot/.env`，最後是根目錄的 `.env`。

本機編碼需要 llama.cpp 的 `llama-server`。可將它加入 `PATH` 或設定 `SENNMEM_LLAMA_SERVER`。把 FP16 GGUF 權重存為 `data/models/bge-m3/bge-m3-FP16.gguf`，也可用 `SENNMEM_PQ16_MODEL` 指定檔案。程序會核對權重的 SHA-256，並只在本機 loopback 啟動編碼服務。使用 CPU 時可設 `SENNMEM_BGE_GPU_LAYERS=0`。[下載與核對 BGE-M3 FP16 GGUF](https://huggingface.co/gpustack/bge-m3-GGUF/blob/main/bge-m3-FP16.gguf)

使用原始碼 checkout 時，資料預設放在專案下。安裝 wheel 時預設使用 `$XDG_DATA_HOME/angela-chatbot`，未設定 XDG 時使用 `~/.local/share/angela-chatbot`。可透過 `ANGELA_HOME` 改寫根目錄。憑證、模型、私人記憶及劇情庫由本機管理，Git 追蹤程式、公開設定、文件與測試。

```bash
.venv/bin/python -m pytest
```

真實向量整合測試需要上述 BGE-M3 權重、llama.cpp 和可用的本機 loopback。

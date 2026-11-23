# Angela

Angela 可透過 Godot 桌寵、本機 console 或聊天平台交談。三種入口共用 AI 核心，以及 SENNMEM 的 L2–L1 聯想記憶插件和角色心理插件。

## 啟動

在這份工作副本執行下列任一入口。

```bash
.venv/bin/angela-desktop
.venv/bin/angela-console
.venv/bin/angela-bot
```

在 KDE Wayland 桌面，按住角色以滑鼠拖曳，在下方對話框輸入訊息。工具選單提供系統名稱和 UTC 時間，核准對話框會列出執行參數。工作副本預設載入 `local_assets/Angela-Balzac.vrm`，其他安裝使用內建的 3D 佔位角色。可用 `--avatar /path/to/model.vrm` 指定自帶資源的人形 VRM 1.0 或 GLB。私人模型只在本機載入。

```bash
.venv/bin/angela-desktop --standalone --action walk --emotion happy
.venv/bin/angela-desktop --mock
.venv/bin/angela-desktop --kwin-movement
```

第一個指令可單獨預覽角色。第二個可在對話框測試 `/action remind`、`/emotion happy` 或一般訊息。第三個連接既有 Chatbot，並開啟限於本次桌寵視窗的自主移動；也可搭配 `--mock`。初始位置、置頂與工作列顯示由 KDE 的視窗規則管理。[桌面設定與驗收](docs/desktop-wayland.md)

Console 可以用 `/identity` 確認身分，用 `/memory_status` 查看可用知識庫。平台啟動器依 `ENABLE_TELEGRAM`、`ENABLE_QQ` 等設定啟用適配器。聊天模型預設使用 `services/core/chatbot/config/openai_tiered.toml`，也可用 `MODEL_CONFIG_PATH` 指定設定檔。

## 專案結構

| 位置 | 職責 |
| --- | --- |
| `apps/desktop/` | Godot 場景、角色控制、聊天氣泡與工具核准介面。 |
| `services/core/` | `agent.py` 服務桌面連線，`adapters/` 連接各平台，`chatbot/` 處理對話、回覆與送達。 |
| `services/desktop_bridge/`、`infra/kwin/` | KDE Wayland 自主移動、KWin 腳本及可匯入的視窗規則。 |
| `packages/plugins/` | `memory/` 負責雙層記憶，`psychology/` 負責角色反應與心理狀態。兩者由核心的 `plugin_manager.py` 載入。 |
| `services/tool_gateway/` | 白名單、逐次核准、執行與審計。可依本機政策選用 Podman 容器。 |
| `services/voice/` | 本機 WAV 語音辨識、合成與嘴型時間序列。 |
| `packages/protocol/` | 桌面事件、工具與角色狀態的 JSON Schema，以及核心與插件共用的 Python 契約。 |
| `assets/`、`local_assets/` | 公開美術與動畫、僅供本機使用的私人素材。 |
| `infra/sandbox/`、`tests/`、`scripts/` | 沙箱映像建置、各模組與跨服務測試、工作副本啟動腳本。 |

桌面連線、語音介面及資料邊界見[架構說明](docs/architecture.md)。劇情語料與圖查詢見[記憶插件說明](packages/plugins/memory/README.md)。模型與第三方程式的來源見 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。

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

桌面入口使用 Godot 4.7.2 stable。可將 `godot` 放入 PATH 或 `.venv/bin/`，或使用 `angela-desktop --godot /path/to/godot`。目前工作副本已備妥 Linux 執行檔。[Godot 4.7.2 官方下載](https://godotengine.org/download/archive/4.7.2-stable/)

Telegram 和 QQ 包含在基本安裝中。其他平台可安裝 `.[adapters]`。在 `.env` 填入啟用平台和回覆模型所需的憑證。程序環境的優先級最高，其次為 `services/core/chatbot/.env`，最後是根目錄的 `.env`。

本機編碼需要 llama.cpp 的 `llama-server`。可將它加入 `PATH` 或設定 `SENNMEM_LLAMA_SERVER`。把 FP16 GGUF 權重存為 `data/models/bge-m3/bge-m3-FP16.gguf`，也可用 `SENNMEM_PQ16_MODEL` 指定檔案。程序會核對權重的 SHA-256，並只在本機 loopback 啟動編碼服務。使用 CPU 時可設 `SENNMEM_BGE_GPU_LAYERS=0`。[下載與核對 BGE-M3 FP16 GGUF](https://huggingface.co/gpustack/bge-m3-GGUF/blob/main/bge-m3-FP16.gguf)

使用原始碼 checkout 時，資料預設放在專案下。安裝 wheel 時預設使用 `$XDG_DATA_HOME/angela-chatbot`，未設定 XDG 時使用 `~/.local/share/angela-chatbot`。可透過 `ANGELA_HOME` 改寫根目錄。憑證、模型、私人記憶及劇情庫由本機管理，Git 追蹤程式、公開設定、文件與測試。

```bash
.venv/bin/python -m pytest
```

Godot 整合測試可設定 `GODOT_BIN="$PWD/.venv/bin/godot"`。真實向量整合測試需要上述 BGE-M3 權重、llama.cpp 和可用的本機 loopback。

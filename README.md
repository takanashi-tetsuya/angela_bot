# Angela

Angela 可透過 Godot 桌寵、本機 console 或聊天平台交談。三種入口共用 AI 核心，以及 SENNMEM 的 L2–L1 聯想記憶插件和角色心理插件。

## 啟動

在這份工作副本執行下列任一入口。

```bash
.venv/bin/angela-desktop
.venv/bin/angela-console
.venv/bin/angela-bot
```

在 KDE Wayland 桌面，Angela 會跟著整個桌面的滑鼠轉動眼睛和頭部。聊天框預設收起，角色下方有一個麥克風按鈕。單擊角色即可打開下方對話框，再點一下角色、按聊天框的 × 或按 Esc 都會收起對話框，角色會留在桌面。按住角色並移動滑鼠可拖曳桌寵。畫面上透明的區域會把點擊交給下方視窗。工具選單可讀取授權檔案、執行沙盒測試及預覽寫檔操作，也可輸入 `/dev 執行測試 test_math.py`。工作副本預設載入 `local_assets/Angela-Balzac.vrm`，其他安裝使用內建的 3D 佔位角色。可用 `--avatar /path/to/model.vrm` 指定自帶資源的人形 VRM 1.0 或 GLB。私人模型只在本機載入。

```bash
.venv/bin/angela-desktop --standalone --action walk --emotion happy
.venv/bin/angela-desktop --mock
.venv/bin/angela-desktop --kwin-movement
```

第一個指令可單獨預覽角色。第二個可在對話框測試 `/action remind`、`/emotion happy` 或一般訊息。第三個連接既有 Chatbot，並開啟限於本次桌寵視窗的自主移動；也可搭配 `--mock`。初始位置、置頂與工作列顯示由 KDE 的視窗規則管理。[桌面設定與驗收](docs/desktop-wayland.md)

Console 可以用 `/identity` 確認身分，用 `/memory_status` 查看可用知識庫。平台啟動器依 `ENABLE_TELEGRAM`、`ENABLE_QQ` 等設定啟用適配器。聊天模型預設使用 `services/core/chatbot/config/openai_tiered.toml`，也可用 `MODEL_CONFIG_PATH` 指定設定檔。

點一下角色下方的麥克風即可連續用中文交談。說完稍停，Angela 會用聲音回答並同步嘴型。再點一次就會停止收音與朗讀。聊天框內另有「日語錄音」和日語「連續」模式。桌面聊天會沿用同一使用者的文字和語音記憶。[語音與授權](docs/voice.md) · [開發工具與人工批准](docs/tool-gateway.md) · [效能與測試](docs/desktop-performance.md)

桌寵可使用 Qwen 的女性情緒聲線，再以私人 LunaJP 模型轉換音色。可單獨輸出同一句話的 Qwen 原聲與 Luna 試聽檔。[聲線設定與對照試聽](docs/voice.md#女性情緒聲線與-luna-基底)

在桌寵視窗按 **F3** 可預覽分層動作，觀察說話、點頭與步態如何同時混合。附檔的 CC0 動作也可在這裡比較。[角色動作、外部剪輯與分階段驗收](docs/character-motion.md)

開發動畫時可執行 `.venv/bin/angela-desktop --playground`。在「品質」頁可直接中斷兩個手勢、比較慣性轉場與交叉淡化、檢查骨架和足部接觸。離線預覽與桌寵使用相同的角色控制器。[Animation Playground 操作與驗收](docs/animation-playground.md) · [自然動作架構與研究](docs/natural-motion.md)

## 自主任務

獨立的 Python 排程服務可在關閉桌寵後繼續研究、監測及執行已授權的開發工作。桌面聊天框可輸入 `/task help`，終端機可用 `.venv/bin/angela-agent list` 查看任務。例如，輸入 `/task create "追蹤發版條件" --watch release.md --until-text READY --every 300 --runs 24` 可定期檢查授權工作區中的文件。符合條件時，Angela 會主動報告結果。[設定服務、批准、研究筆記與恢復](docs/autonomous-agent.md)

## 專案結構

| 位置 | 職責 |
| --- | --- |
| `services/orchestrator/` | 持久化目標、計畫、排程、條件喚醒、派工與結果驗證。 |
| `services/workers/`、`services/proactive/` | 分工研究、程式與監測，保存研究證據、變更和工作偏好。 |
| `apps/desktop/` | Godot 場景、角色控制、聊天氣泡與工具核准介面。 |
| `services/core/` | `agent.py` 服務桌面連線，`adapters/` 連接各平台，`chatbot/` 處理對話、回覆與送達。 |
| `services/desktop_bridge/`、`infra/kwin/` | KDE Wayland 跨螢幕視線追蹤、自主移動與視窗規則。 |
| `packages/plugins/` | `memory/` 負責雙層記憶，`psychology/` 負責角色反應與心理狀態。兩者由核心的 `plugin_manager.py` 載入。 |
| `services/tool_gateway/` | 具名工具、四級權限、Rootless Podman、Codex 沙盒及審查、人工批准與審計。 |
| `services/voice/` | 本機 WAV 語音辨識、合成與嘴型時間序列。 |
| `packages/protocol/` | 桌面事件、工具與角色狀態的 JSON Schema，以及核心與插件共用的 Python 契約。 |
| `assets/`、`local_assets/` | 公開美術與動畫、僅供本機使用的私人素材。 |
| `infra/sandbox/`、`tests/`、`scripts/` | 沙箱映像建置、各模組與跨服務測試、工作副本啟動腳本。 |

桌面連線、語音介面及資料邊界見[架構說明](docs/architecture.md)。劇情語料與圖查詢見[記憶插件說明](packages/plugins/memory/README.md)。模型與第三方程式的來源見 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。

## 使用記憶庫

桌面端的安潔拉使用《樂園追放》電影人格與獨立劇情庫。可在聊天框輸入 `/tei ディンゴ` 查詢劇情，或告訴她希望使用的稱呼。桌面重新啟動後，同一身分可繼續沿用已保存的個人記憶。[角色資料、來源與個人記憶](docs/desktop-character.md)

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

# 開發工具與批准

桌寵的「工具」選單與聊天框中的 `/dev` 共用同一個獨立 Python Gateway。選單適合直接指定操作。`/dev` 讓 Chatbot 將使用者這一則開發需求轉成一項具名操作，只將提案交給工具服務。回傳的檔案和執行輸出直接顯示在桌面。批准只能由已驗證的桌面連線針對一次請求提交。

| 權限 | 可執行的操作 | 決定 |
| --- | --- | --- |
| L0 | 系統名稱、UTC 時間、讀取開發目錄中的授權文字檔 | 自動 |
| L1 | 在 Rootless Podman 執行一個 Python unittest 檔，可列出最多七個依賴檔 | 自動 |
| L2 | 寫入指定文字檔，或讀取指定的 Python 或 Godot 官方文件頁面 | 每次預覽後由使用者批准 |
| L3 | sudo、系統配置、刪除檔案 | Gateway 拒絕，留給使用者在系統外處理 |

授權的開發目錄是 `$ANGELA_HOME/tool_workspace/`。在原始碼工作副本預設為根目錄下的 `tool_workspace/`，由 Gateway 以 0700 建立。將要測試的腳本或要授權的資料放在這裡。既有子目錄可以使用。檔名可使用 ASCII 英數、連字號、底線及句點，支援的資料格式見 [workspace.py](../services/tool_gateway/workspace.py)。私人對話、角色模型、金鑰、隱藏路徑、連結與上層目錄均在授權範圍外。

例如，可輸入 `/dev 執行測試 test_math.py`，或開啟工具選單指定測試及依賴檔。輸入 `/dev 寫入 notes.md hello` 會先看到檔名、完整內容及原有版本，再選「允許」或「拒絕」。寫入採原子替換，授權後若原檔版本改變便停止。用 `/dev 讀取 notes.md` 查看結果。使用 `--mock` 可試用以上指令。真實模式使用既有 `chat_fast` 路由產生提案。

## 執行邊界

「讀取開發文件」接受 Python 3 或 Godot stable 官方文件的完整 HTTPS 網址。可以在選單貼上網址，也可以鍵入 `/dev 讀取 https://docs.godotengine.org/en/stable/classes/class_skeleton3d.html`。批准畫面會顯示完整目標網址。允許的請求只讀取一頁，回傳最多 4 KiB，且不跟隨重新導向。

每條桌面連線持有自己的 Gateway 子程序，使用私有標準輸入輸出交換 JSON。L2 核准綁定完整參數、原始檔版本和連線，60 秒失效，批准時重新檢查有效政策。日誌位於 `$ANGELA_HOME/logs/tool_gateway.jsonl`，權限為 0600，包含指令、請求 ID、決定、執行狀態和退出碼。同一個 L2 請求的獨立審查紀錄以 `review_allowed`、`review_denied`、`review_unconfigured` 或 `review_unavailable` 標示模型放行、拒絕、未配置或服務異常；後續的 `approved` 才代表使用者同意。執行輸出有長度上限。讀檔的結果和欲寫入的正文以摘要記錄，以免日誌另存一份私人檔案。

L1 採 Rootless Podman、唯讀根檔案系統、獨立 /work tmpfs、無網路，限制 1 CPU、128 MiB、32 個程序與 12 秒容器時限。只透過 stdin 送入點名的 Python 檔案。不再掛載 Codex 沙盒或其他指定的主機檔案；Podman 使用自身的 Linux 命名空間與預設 seccomp 政策。子程序以非 root 執行，清除 capabilities、代理設定和額外環境。Podman 不可用時，測試會失敗並回報原因。L2 外連由主機端限定的 HTTPS 操作執行，不開放容器網路。[容器配置](../services/tool_gateway/sandbox_manager.py) · [政策](../services/tool_gateway/policies/default.yaml)

## 直接引用的 Codex 程式碼

專案保留 OpenAI Codex `rust-v0.166.0` 的 Linux 沙盒與 Guardian reviewer 的原始碼、政策及授權，作為歷史來源和可選審查介面。日常工具執行不再呼叫外部 Codex CLI。固定診斷由原生唯讀介面執行；L1 測試使用 Rootless Podman 的隔離。只有可選 Guardian 審查介面需要 Rust 構建。

### Codex 風格沙盒執行（已實作，按任務授權）

依 [個人代理 Core 架構](personal-agent-architecture.md) 的決定，一般 shell 能力只透過 vendored `codex-linux-sandbox` helper（bubblewrap + seccomp）與 `SandboxGateway` 授予：預設唯讀、逐任務宣告可寫根目錄、網路僅經 Gateway loopback proxy 網域白名單、清除環境並限制時間與輸出。家目錄、憑證、隱藏路徑與 `.angela-recovery` 永遠在沙盒外。

核准模式比照 Codex 由操作者選擇：**manual**（除自動 L0 讀取外逐次人工確認）、**auto-review**（硬性政策先審，再由 Guardian 風格的本機模型覆核，准許即在沙盒內執行；模型拒絕、故障或輸出無效即拒絕）、**full access**（沙盒內免逐次確認，但沙盒邊界與永久拒絕仍然有效）。審查只看到本次工具請求，不看完整對話或其他應用歷史。

可寫根目錄採逐任務宣告：`tool_workspace/` 是預設可寫根；任務建立或提案時可額外宣告其他目錄，Gateway 驗證路徑（不可為家目錄根、不可含符號連結或隱藏路徑）、記錄於批准預覽與回執，沙盒只掛這次宣告的根。首次宣告新目錄需一次人工確認，同一任務內沿用已確認的根。

網路採 managed-proxy 姿態：沙盒內處理序只能透過 Gateway 管理的 proxy 外連，proxy 依任務的網域白名單放行；沙盒內直接網路存取被封鎖。不需要網路的任務使用空白白名單。

`sudo`、權限提升、系統配置與檔案刪除在任何模式下都由 Gateway 拒絕，留在系統外由操作者執行。

此沙盒與核准架構已完成實作並通過實機驗收（工作區限定、無憑證與家目錄存取、managed-proxy 網路姿態、三種核准模式與 Guardian 故障 fail-closed）。預設在未部署 root 所有且雜湊釘選的 helper，或呼叫端未明確掛載 `GatewaySandboxBridge` 時一律 fail-closed 維持關閉；一般對話維持原有封閉工具集，L3（sudo、系統配置、刪除）與 `/test_review` 維持原有邊界。

#### Helper 建置與操作手冊（已驗證）

`codex-linux-sandbox` helper 已從 vendored 原始碼建置並在本機驗證（bubblewrap 0.13.1，system bwrap 路徑）。建議使用部署腳本 [install_sandbox_helper.sh](../scripts/install_sandbox_helper.sh) 分階段建置、安裝與驗證：

```sh
# 1. 一般使用者建置（勿以 root 執行 cargo）
./scripts/install_sandbox_helper.sh --build

# 2. 操作者一次性以 root 安裝並寫入 SHA-256 釘選檔
sudo ./scripts/install_sandbox_helper.sh --install \
  --binary third_party/codex/codex-rs/target/release/codex-linux-sandbox

# 3. 一般使用者驗證權限、雜湊與 bwrap 冒煙測試
./scripts/install_sandbox_helper.sh --verify
```

或手動重建：

```sh
cd third_party/codex/codex-rs
OPENSSL_DIR=/usr LIBRARY_PATH=/usr/lib/openssl-3 CFLAGS="-I/usr/include/openssl-3" \
  cargo build --release --package codex-linux-sandbox
```

本機 openssl-3 套件不提供 `/usr/include/openssl-3`，但標頭實際位於 `/usr/include/openssl-3/`；腳本會自動偵測並帶入 `OPENSSL_DIR=/usr`、`LIBRARY_PATH=/usr/lib/openssl-3` 與 `CFLAGS=-I/usr/include/openssl-3` 通過 openssl-sys 建置。產物為單一靜態連結 OpenSSL 的 release 二進位（約 72–75 MB）。

操作要點（Gateway 封裝見 [codex_sandbox.py](../services/tool_gateway/codex_sandbox.py)）：

- **執行檔命名、路徑與雜湊釘選**：helper 以 re-exec 兩階段運作（外層 bwrap → 內層 seccomp）。外層將 `current_exe` 作為第二階段執行檔路徑，並在系統 bwrap 支援 `--argv0` 時設定 `--argv0 codex-linux-sandbox`；因此執行檔必須位於沙盒內唯讀可見且不可被寫入或取代的位置。正式部署須由操作者一次性安裝至 root 所有、非群組/全員可寫的路徑（預設 `/usr/local/lib/angela/codex-linux-sandbox`，mode `0755`），**檔名必須恰為 `codex-linux-sandbox`**，並以同路徑 `.sha256` 檔或 `.env` 的 `ANGELA_SANDBOX_HELPER_SHA256` 釘選雜湊。Gateway 預設嚴格 fail-closed：未安裝、非 root、可寫、使用符號連結、與可寫根重疊或雜湊不符一律拒絕。
- **Permission profile JSON**（`--permission-profile`，tagged 格式，由 Gateway 依已驗證的可寫根產生，不暴露給模型）：

  ```json
  {"type":"managed",
   "file_system":{"type":"restricted","entries":[
     {"path":{"type":"special","value":{"kind":"minimal"}},"access":"read"},
     {"path":{"type":"path","path":"/abs/writable/root"},"access":"write"},
     {"path":{"type":"path","path":"/abs/writable/root/.angela-recovery"},"access":"none"}]},
   "network":"restricted"}
  ```

  注意三層 tag：profile 用 `type`（`managed`/`disabled`/`external`），路徑用 `type`（`path`/`glob_pattern`/`special`），special path 用 `kind`（`minimal`/`root`/`tmpdir`/…）。`minimal` 可讀根會自動帶入 `/bin /sbin /usr /etc /lib /lib64` 等平台預設路徑；缺漏時沙盒內連 `/bin/true` 都會因缺動態連結器而 `execvp ... No such file or directory`（此錯誤訊息易誤導為掛載失敗）。可寫根內的私有 `.angela-recovery` 目錄由 Gateway 以 `"access": "none"` 遮蔽。
- **`/proc` 策略**：一般主機保留預設（不傳 `--no-proc`，由 helper 掛載私有 `--proc /proc`，且上游內建 `preflight_proc_mount_support` 失敗回退）；在已知不允許掛載 `/proc` 的受限容器環境中，可在 `.env` 設定 `ANGELA_SANDBOX_NO_PROC=1`（或驗證時帶 `--no-proc`）顯式跳過 `/proc` 掛載並重新驗證。
- **資源與環境限制**：Gateway 清除子程序環境（只保留 `PATH`、`LC_ALL`、`LANG` 與 `HOME=/nonexistent`），預設逾時 30 秒（硬上限 120 秒，超時回傳碼 124 並終止整個程序群組），stdout+stderr 合併上限預設 32 KiB（硬上限 256 KiB，超限回傳碼 122 並終止）。
- **網路（Managed Proxy 白名單）**：未宣告網域白名單（空白名單）時固定 `network: "restricted"`（bwrap `--unshare-net` + seccomp 封鎖 `AF_INET`，不啟動 proxy）。宣告網域白名單時，Gateway 啟動純 Python 標準庫的 loopback HTTP/CONNECT proxy（[managed_proxy.py](../services/tool_gateway/managed_proxy.py)），並透過 `codex-linux-sandbox --managed-network "{}"` 將 proxy 橋接進隔離的網路命名空間；沙盒內直連仍被封鎖，proxy 僅放行白名單網域與允許埠號（預設 80/443），且拒絕非公網 IP（防 SSRF/DNS rebinding），不進行 TLS 攔截。
- **核准模式、永久邊界與預覽/回執**（[approval_policy.py](../services/tool_gateway/approval_policy.py) · [sandbox_gateway.py](../services/tool_gateway/sandbox_gateway.py)）：
  - 操作者可透過 `.env` 的 `ANGELA_APPROVAL_MODE`（預設 `manual`）或操作者介面切換 `manual`、`auto-review`、`full-access`；未知值一律 fail-closed 拒絕。
  - **永久邊界（所有模式包含 `full-access` 皆由 Gateway 拒絕）**：`sudo`/權限提升、系統配置與檔案刪除命令由 Gateway 硬政策直接回傳 L3 拒絕（此為命令層防禦深度，實體邊界仍由 bwrap/seccomp/`PR_SET_NO_NEW_PRIVS` 強制）。
  - **首次宣告額外可寫根**：預設可寫根為 `tool_workspace/`；任務首次宣告額外可寫目錄時，在任何模式（含 `auto-review` 與 `full-access`）都必須經一次人工確認，確認後記錄於 `receipts.sqlite` 的 `confirmed_roots` 表供同一任務後續沿用，跨任務不共用。
  - **Guardian 風格覆核（`auto-review`）**：[codex_guard.py](../services/tool_gateway/codex_guard.py) 的 `review_sandbox_request` 只傳送本次工具請求欄位（不含對話歷史），透過 `local_reviewer.review_endpoint()` 按需啟動並在審查結束立即釋放，逾時上限 15 秒；在 `auto-review` 模式下，未配置、逾時、審查器故障、前景忙碌或輸出無效一律 fail-closed 拒絕。
  - **預覽、回執與相容性**：批准預覽與 `receipts.sqlite` 持久回執皆記錄命令、`writable_roots`、`allowed_domains`、`network_mode` 與 proxy 摘要；審計日誌僅記錄輸出 SHA-256 摘要不落盤正文。既有 `/test_review`、`/test_approve`、`/test_deny`（`reviewed_run_test`）在任何模式下皆維持一次性人工核准不變。
- 已驗證隔離效果：可寫根內寫入成功；`/etc`、未宣告路徑唯讀或不可見；家目錄與隱藏路徑不可見；`.angela-recovery` 拒絕存取；空白名單直連網路被封鎖；managed-proxy 僅放行白名單網域並封鎖非白名單與直連；超時與輸出上限可確實終止子程序；本機環境預設 `/proc` 與 `--no-proc` 皆已通過驗證。

Guardian 使用上游同步審查模板、租戶政策、結構化 schema 和直接編譯的 Rust 判讀程式。Angela 把這次操作交給本機模型，再把判讀結果交給硬性政策。模型拒絕、故障或輸出無效時，已啟用的審查流程拒絕該操作。模型准許的 L2 仍須人工批准。審查只使用此次工具請求；聊天帳號的完整對話及其他應用的歷史不提供給審查模型。Codex 託管服務的 reviewer 權重與服務端狀態由 OpenAI 管理。[OpenAI Docs 的自動審查說明](https://developers.openai.com/api/docs/guides/agents-api/sessions/approvals)

原始碼安裝可在根目錄編譯審查介面。

```bash
cargo build --release --locked --manifest-path infra/codex_guardian/Cargo.toml
install -m755 infra/codex_guardian/target/release/angela-guardian .venv/bin/angela-guardian
```

本工作副本會在收到 L2 提案時啟動本機 Qwen3.5-9B，審查完成後即釋放模型。其他安裝可在 `$ANGELA_HOME/data/models/guardian/local.toml` 填入 `server` 和 `model` 的絕對路徑（分別指向 llama-server 和 GGUF），以及整數 `gpu_layers`，並將該檔權限設為 0600。若已有常駐本機相容模型服務，可改用 `ANGELA_GUARDIAN_PORT` 和 `ANGELA_GUARDIAN_MODEL`。兩種方式都只連線到 `127.0.0.1`。未配置模型的新安裝仍依 L0–L3 硬性政策處理，L2 逐次人工批准。沙盒映像可在具備 Rootless Podman 的 Linux 主機建立。

```bash
podman pull docker.io/library/python@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
podman build --network=none --pull=never -t localhost/angela-tool-sandbox:m4 -f infra/sandbox/Containerfile infra/sandbox
ANGELA_TEST_PODMAN=1 .venv/bin/python -m unittest tests.mind.test_native_diagnostics -v
```

## 自主任務的授權與回執

每個任務有自己的有效期限和具名工具參數。父服務透過獨立的操作員管道登記範圍或送出使用者決定。工作管道在啟動時即綁定單一任務，能執行已授權操作並讀取該任務的回執。模型和子代理只取得該步所需的資料。相同 Unix 帳號的服務和已安裝的 Python 插件屬於受信任程式。[任務管道](../services/tool_gateway/task_client.py) · [權限實作](../services/tool_gateway/task_execution.py)

一次性 L2 核准會顯示檔案完整內容與版本，或完整的官方文件及公開 GitHub Issue 網址。若在建立任務時明確授予持續唯讀權限，Gateway 可在期限內重查同一個公開來源。GitHub 查詢只向官方 API 匿名取得該議題的標題、狀態、更新時間、留言數、編號及網址。暫停會撤回畫面上的核准憑證，恢復後需要新的預覽。撤銷永久終止該任務授權。[GitHub Issue 讀取接口](https://docs.github.com/en/rest/issues/issues#get-an-issue)

任務的檔案觀測讀取完整 UTF-8 內容，單檔上限為 8 KiB。超過上限會回報錯誤，因此檔尾變更也能反映於條件比對和證據摘要。

執行帳本位於 `$ANGELA_HOME/data/tool_gateway/receipts.sqlite`。Gateway 在動作開始前將唯一執行 ID 寫入帳本。相同 ID 與參數的重送可讀回已完成結果；跨任務或參數不符的重送會被拒絕。若程序在外部動作開始後、回執寫入前遭中斷，執行結果標記為不確定，須先由使用者核對實際檔案與日誌。已開始的受限操作與同一任務的撤銷依序處理。操作員可以透過 `TaskGatewayAdmin.inspect(task_id, execution_id)` 查閱到期或撤銷後的回執。[執行帳本](../services/tool_gateway/task_ledger.py) · [跨任務與中斷測試](../tests/security/test_task_gateway.py)


## 本機唯讀診斷（桌寵及 Telegram）

在根目錄 `.env` 中設定 `ANGELA_HOST_DIAGNOSTICS=1` 開啟本機私聊的固定診斷。Telegram 還需設定 `ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID` 為自己的數字 ID、啟用白名單並將同一 ID 加入 `allowed_users`。只能在這個帳號的私聊使用；群聊、其他平台和其他帳號沒有授權。

可輸入 `/diag` 查詢能力，`/diag os`、`/diag time`、`/diag cpu`、`/diag ram`、`/diag disk`、`/diag gpu` 執行固定診斷，也可說「幫我查看顯存」或「幫我查看內存」。執行透過原有 Gateway L0 規則及固定原生唯讀模組，不執行任意 Shell，沒有模型提供的路徑、網路、檔案寫入或批准接口。此模組由有時限及輸出限制的獨立子程序執行；Linux 系統資料來自標準函式庫與固定 proc 路徑，GPU 資料來自系統 NVML。若驅動或平台不足就回報失敗。自然語言查詢成功後將本輪請求與實測資料交給本機純文字模型，以日文自然回覆；程式另附未經改寫的實測數值及 UTC 時間。這種人格化回覆送達後進入工作記憶，供後續對話參照；不寫入長期事實記憶。直接斜線命令或模型敘述失敗時，只輸出英文字段與原始資料，不進入工作記憶。模型只負責敘述，沒有工具接口或後續執行權。

不需要記住指令：若使用者在已授權私聊提出明確的電腦狀態查詢，而常見措辭未直接匹配，系統將本輪請求交給配置的 HTTP loopback 本機文字模型。模型僅能從該請求允許的具名診斷中選出一項（或拒絕），之後仍由同一 Gateway 執行。無模型時不執行不明確請求；多項、任意 Shell、寫入、背景或模型自行生成的指令不在此接口範圍。

### 本機安裝與測試

固定診斷不需要 Podman、Codex CLI、Rust 或額外 Python 套件。Podman 僅在執行已註冊的開發測試工具時啟用，使用前須由操作者安裝 rootless 環境並建立上述固定映像，不能將主機 Shell、任意命令、使用者家目錄、憑證、容器 API socket 或 GPU 裝置交給模型。請使用受信任的 Podman 配置，不要替容器設定額外預設掛載、網路或權限。容器仍與主機共用 Linux 核心，不能宣稱等同虛擬機隔離。

舊實驗版的 `ANGELA_DIAGNOSTICS_SANDBOX_BIN` 與 `ANGELA_CODEX_BIN` 不再參與執行，可從 `.env` 移除。原本固定診斷及 Telegram 授權仍必須保留；在私人聊天可用 `/diag gpu` 或自然語言查詢。

每次成功診斷會記錄 `Host diagnostic completed`，本機模型請求會記錄 `Local structured text request` 及模型名稱與 schema；不記錄對話文字或金鑰。常見措辭無需模型選擇，但仍會在工具完成後呼叫模型生成回覆。

### 一次性審核的已登記測試

操作者可額外啟用 `ANGELA_REVIEWED_TESTS=1`，在 `.env` 指定一個已由人員審查的 `ANGELA_REVIEWED_TEST_FILE`（專用工作目錄內的相對 `.py` 路徑）及其 `ANGELA_REVIEWED_TEST_SHA256`（完整內容的 SHA-256）。此測試不接收聊天或模型提供的檔名、程式內容或命令參數，也不允許自主任務授權。

在已授權私聊中說「執行已登記的測試」或「登録済みのテストを実行して」，本機模型只可選擇提出該項測試或拒絕；不提供任意 Shell。若需要排查模型，可直接用 `/test_review` 提案。Gateway 檢查固定政策、檔案摘要及可選審查器，然後顯示檔名、sandbox、摘要與本次核准 ID。使用 `/test_approve ID` 或 `/test_deny ID`，在最多 60 秒內作出一次決定。相同 ID 不得重複使用，其他帳號、群組、重啟後的舊 ID 均無效。核准時重新驗證設定及實際送進容器的檔案內容；檔案變動即拒絕。沒有模型產生的命令可在主機上執行。結果直接返回該私聊，審計只記錄結果摘要，不保存測試輸出正文。

### 時間與公開城市天氣

主模型的每次正常回覆都附有應用程式提供的當前時鐘，精確至分鐘，不會將時間當作歷史記憶。已授權私聊可在 `.env` 設定 `ANGELA_TIMEZONE=Asia/Tokyo`，未設定時使用主機時區；其他會話只取得 UTC。明確詢問「現在幾點」或「今何時？」會即時讀取時鐘並由本機模型組織回覆。

天氣功能預設關閉；操作者可在 `.env` 選擇 `ANGELA_WEATHER_ENABLED=1` 並設定 `ANGELA_WEATHER_LOCATION=Tokyo, Japan`（可省略，當未指定城市時會詢問）。僅在已授權私聊的明確查詢中使用固定的 Open-Meteo HTTPS 地理編碼與預報接口，傳送公開城市名及氣象查詢座標，不傳送對話、記憶、憑證或精確住址。支援今日、明日與目前天氣，例如「東京明天天氣」「今日の天気を教えて」，也可使用 `/weather Tokyo, Japan`。城市模糊或外部接口失敗時不猜測。自然語言回覆由本機模型組織並附上帶時間與地點的原始氣象數值及來源，送達後進入工作記憶；斜線命令及模型敘述失敗只回傳英文資料，不進入工作記憶。氣象資料是模型推估與預報，不是直接觀測；服務依其使用條款及來源標註使用。[Open-Meteo 預報 API](https://open-meteo.com/en/docs) · [城市查詢 API](https://open-meteo.com/en/docs/geocoding-api)。

### Native diagnostic proposal review

設定 `ANGELA_REVIEWED_DIAGNOSTIC_AGENT=1` 可讓有權限的自然語言本機診斷使用原生 tool call；模型提交 argv 和理由，獨立本地規則只將與既有已註冊唯讀診斷完全一致的提案交給原有 Gateway。Gateway 再次驗證並執行固定診斷模組，模型收到與 call ID 配對的真實 tool observation，最後生成自然語言回覆。未知命令不執行，已有的 Podman 註冊測試仍走一次性人工審核。沒有新增主機 Shell 執行器。斜線診斷仍直接輸出英文實測資料。

### Workspace recovery

既有受審核的 `write_file` 變更現在在覆寫前，以 SHA-256 保存舊版本於同一資料夾的私有 `.angela-recovery/<digest>`。若備份失敗，原檔案不會被覆寫。審核日誌記錄變更前後的雜湊，而不記錄舊檔內容；成功結果顯示舊版本雜湊。資料夾不屬於模型的檔案存取範圍，操作者可在本機查看舊檔並手動復原；只有已存在的檔案被覆寫時才建立備份，新建檔案不需要備份。備份不會自動刪除，操作者可依需要管理。這不是任意 Shell 或系統層復原功能，Podman 測試依然不直接掛載主機工作區。

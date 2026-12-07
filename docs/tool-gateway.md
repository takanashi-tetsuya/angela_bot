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

L1 採 Rootless Podman、唯讀根檔案系統、獨立 /work tmpfs、無網路，限制 1 CPU、128 MiB、32 個程序與 12 秒容器時限。只透過 stdin 送入點名的 Python 檔案。容器中掛入的主機檔案只有釘版的 Codex 沙盒執行檔，掛載唯讀。子程序以非 root 執行，清除 capabilities、代理設定和額外環境。Podman 不可用時，測試會失敗並回報原因。L2 外連由主機端限定的 HTTPS 操作執行，不開放容器網路。[容器配置](../services/tool_gateway/sandbox_manager.py) · [政策](../services/tool_gateway/policies/default.yaml)

## 直接引用的 Codex 程式碼

專案保留 OpenAI Codex `rust-v0.166.0` 的 Linux 沙盒、Guardian reviewer、原始審查政策與授權。原生診斷使用匹配版 `codex sandbox`，只讀取最小系統資源和專屬工作目錄。Podman 中的測試再經 Codex Linux helper，以 external filesystem profile 和 restricted network 疊加原生 syscall 過濾。可用 `ANGELA_CODEX_BIN` 指定該版 Codex 絕對路徑。[上游原始碼](https://github.com/openai/codex/tree/6ff1e1ca3b30fc8b914720681fcf5fe62e95f856) · [副本與來源](../third_party/codex/PROVENANCE.md)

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
ANGELA_TEST_CODEX=1 ANGELA_TEST_PODMAN=1 .venv/bin/python -m pytest tests/security tests/integration/test_gateway_service.py
```

## 自主任務的授權與回執

每個任務有自己的有效期限和具名工具參數。父服務透過獨立的操作員管道登記範圍或送出使用者決定。工作管道在啟動時即綁定單一任務，能執行已授權操作並讀取該任務的回執。模型和子代理只取得該步所需的資料。相同 Unix 帳號的服務和已安裝的 Python 插件屬於受信任程式。[任務管道](../services/tool_gateway/task_client.py) · [權限實作](../services/tool_gateway/task_execution.py)

一次性 L2 核准會顯示檔案完整內容與版本，或完整的官方文件及公開 GitHub Issue 網址。若在建立任務時明確授予持續唯讀權限，Gateway 可在期限內重查同一個公開來源。GitHub 查詢只向官方 API 匿名取得該議題的標題、狀態、更新時間、留言數、編號及網址。暫停會撤回畫面上的核准憑證，恢復後需要新的預覽。撤銷永久終止該任務授權。[GitHub Issue 讀取接口](https://docs.github.com/en/rest/issues/issues#get-an-issue)

任務的檔案觀測讀取完整 UTF-8 內容，單檔上限為 8 KiB。超過上限會回報錯誤，因此檔尾變更也能反映於條件比對和證據摘要。

執行帳本位於 `$ANGELA_HOME/data/tool_gateway/receipts.sqlite`。Gateway 在動作開始前將唯一執行 ID 寫入帳本。相同 ID 與參數的重送可讀回已完成結果；跨任務或參數不符的重送會被拒絕。若程序在外部動作開始後、回執寫入前遭中斷，執行結果標記為不確定，須先由使用者核對實際檔案與日誌。已開始的受限操作與同一任務的撤銷依序處理。操作員可以透過 `TaskGatewayAdmin.inspect(task_id, execution_id)` 查閱到期或撤銷後的回執。[執行帳本](../services/tool_gateway/task_ledger.py) · [跨任務與中斷測試](../tests/security/test_task_gateway.py)


## 本機唯讀診斷（桌寵及 Telegram）

在根目錄 `.env` 中設定 `ANGELA_HOST_DIAGNOSTICS=1` 開啟本機私聊的固定診斷。Telegram 還需設定 `ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID` 為自己的數字 ID、啟用白名單並將同一 ID 加入 `allowed_users`。只能在這個帳號的私聊使用；群聊、其他平台和其他帳號沒有授權。

可輸入 `/diag` 查詢能力，`/diag os`、`/diag time`、`/diag cpu`、`/diag ram`、`/diag disk`、`/diag gpu` 執行固定診斷，也可說「幫我查看顯存」或「幫我查看內存」。執行透過原有 Gateway L0 規則及匹配版本的 Codex 沙盒，沒有參數、任意 Shell、網路、檔案寫入或批准接口。若沙盒、GPU 驅動或平台權限不足就回報失敗，不降級到無沙盒執行。輸出直接回覆使用者，不交給模型產生新指令。

不需要記住指令：若使用者在已授權私聊提出明確的電腦狀態查詢，而常見措辭未直接匹配，系統將本輪請求交給配置的 HTTP loopback 本機文字模型。模型僅能從該請求允許的具名診斷中選出一項（或拒絕），之後仍由同一 Gateway 執行。無模型時不執行不明確請求；多項、任意 Shell、寫入、背景或模型自行生成的指令不在此接口範圍。

### 不安裝完整 Codex CLI 的固定診斷後端（實驗性）

本機唯讀診斷可改用專案提供的 `angela-host-diagnostic`，由原始碼編譯的 `codex-linux-sandbox` 執行子程序。它只接受既有六項診斷的具名操作，不接受 Shell、路徑或自訂引數。它使用上游的 typed permission profile，維持最小系統讀取、唯讀工作目錄和禁用網路。這不改變 Telegram 私聊授權、不授予自主任務權限；其他開發工具與 Podman 路線保持原狀。

在已完成 Python 環境初始化的 Linux 主機安裝 Rust/Cargo 和系統 bubblewrap，再執行：

```bash
./scripts/build-native-diagnostics.sh
```

此腳本取得固定的上游 commit，僅編譯 Linux 沙箱與 Angela 的固定診斷介面，不編譯或安裝完整 Codex CLI，也不需要 OpenAI API key。將 `.env` 中 `ANGELA_DIAGNOSTICS_SANDBOX_BIN` 指定為 `.venv/bin/angela-host-diagnostic` 的絕對路徑。若設定該路徑但 helper 缺少或失敗，直接回報錯誤，不回退到其他途徑。未設定時保留舊版相容路徑。

注意：Python 路由與拒絕路徑已可用單元測試檢查；Rust helper 尚待支援 Linux 主機的實際構建與固定診斷測試。若 GPU 裝置不可見，診斷應失敗，而不是放寬隔離。請保留原有權限限制。先以受授權的私聊 `/diag os`、`/diag gpu` 驗證。

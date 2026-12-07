# 聊天平台

一般 `./start` 同時啟動桌寵以及已啟用的平台；`./start --bot` 只啟動平台，`./start --no-bot` 只啟動桌寵。兩個程序各自保有會話資料與存取邊界，使用同一配置中的模型路由。桌寵正常退出時停止其子 Bot；另行啟動的 Bot 不受影響。平台失敗會顯示日誌但不終止桌寵；不要同時以同一 Token 啟動多個 Bot。

平台由同一個 Angela 對話核心處理訊息、回覆及本機 Mem0 記憶。平台回覆預設使用 Angela 人設與日語。使用者、聊天室及話題沿用各適配器的識別方式。預設沒有預載電影經歷或知識庫；可以在配置中登記文件庫及讀者範圍。 [配置與知識庫遷移](deployment.md)

1. 複製 `config.example.toml` 和 `.env.example`，分別命名為 `config.toml` 和 `.env`。在 `[platforms.telegram]` 或 `[platforms.qq]` 設定 `enabled = true` 與允許名單，憑證填入 `.env`。
2. 設定雲端模型，或沿用這台機器已安裝的 Qwen3-VL。使用 `./start --bot --local-model` 可指定本機推理，啟動器會重用既有的權重和 `llama-server`。平台模式只配置 Python 依賴。
3. 執行 `./start --bot --check` 檢查已啟用的適配器、依賴、必要設定、監聽埠衝突及模型路由。這一步在本機檢查，可用 `--check --local-model` 預檢本機推理路由。
4. 執行 `./start --bot` 前景啟動，按 Ctrl+C 停止。如果沿用現有 SENNMEM／Aevnema 機器人帳號，先關閉使用同一組憑證的舊程序，讓 Angela 接手接收訊息。

舊部署未建立 `config.toml` 時，仍按程序環境、`services/core/chatbot/.env`、根 `.env` 的順序載入。平台模式支援 `PERSONA_CONFIG_PATH` 指定其他人設。已裝好依賴時也可使用 `.venv/bin/angela-bot`。

## 平台設定

表中列出各平台與對應的環境變數。TOML 中改為 `[platforms.<名稱>]`，欄位去掉平台前綴並使用小寫。例如 Telegram 使用 `enabled = true`、`whitelist_enabled = true`、`allowed_users = ["123456789"]` 及 `bot_token_env = "TELEGRAM_BOT_TOKEN"`。

| 平台 | 啟用 | 憑證及必要設定 | 允許名單 |
| --- | --- | --- | --- |
| Telegram | `ENABLE_TELEGRAM` | `TELEGRAM_BOT_TOKEN` | `TELEGRAM_ALLOWED_USERS`、`TELEGRAM_ALLOWED_CHATS` |
| QQ | `ENABLE_QQ` | `QQ_APP_ID`、`QQ_CLIENT_SECRET` | `QQ_ALLOWED_USERS`、`QQ_ALLOWED_CHATS` |
| Discord | `ENABLE_DISCORD` | `DISCORD_BOT_TOKEN` | `DISCORD_ALLOWED_USERS`、`DISCORD_ALLOWED_CHANNELS`、`DISCORD_ALLOWED_GUILDS` |
| Slack | `ENABLE_SLACK` | `SLACK_BOT_TOKEN`、`SLACK_APP_TOKEN` | `SLACK_ALLOWED_USERS`、`SLACK_ALLOWED_CHANNELS`、`SLACK_ALLOWED_TEAMS` |
| Microsoft Teams | `ENABLE_TEAMS` | `TEAMS_CLIENT_ID`、`TEAMS_TENANT_ID`，依部署填入 `TEAMS_CLIENT_SECRET` 或 `TEAMS_MANAGED_IDENTITY_CLIENT_ID` | `TEAMS_ALLOWED_USERS`、`TEAMS_ALLOWED_TENANTS`、`TEAMS_ALLOWED_CONVERSATIONS` |
| 飛書／Lark | `ENABLE_LARK` | `LARK_APP_ID`、`LARK_APP_SECRET` | `LARK_ALLOWED_USERS`、`LARK_ALLOWED_CHATS` |
| 企業微信 | `ENABLE_WECOM` | `WECOM_BOT_ID`、`WECOM_SECRET` | `WECOM_ALLOWED_USERS`、`WECOM_ALLOWED_CHATS` |
| 釘釘 | `ENABLE_DINGTALK` | `DINGTALK_CLIENT_ID`、`DINGTALK_CLIENT_SECRET` | `DINGTALK_ALLOWED_USERS`、`DINGTALK_ALLOWED_CONVERSATIONS` |
| LINE | `ENABLE_LINE` | `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` | `LINE_ALLOWED_USERS`、`LINE_ALLOWED_CHATS` |
| WhatsApp | `ENABLE_WHATSAPP` | `WHATSAPP_APP_SECRET`、`WHATSAPP_VERIFY_TOKEN`、`WHATSAPP_ACCESS_TOKEN`、`WHATSAPP_GRAPH_API_VERSION`、`WHATSAPP_PHONE_NUMBER_ID` | `WHATSAPP_ALLOWED_USERS`、`WHATSAPP_ALLOWED_PHONE_NUMBER_IDS` |
| Messenger | `ENABLE_MESSENGER` | `MESSENGER_APP_SECRET`、`MESSENGER_VERIFY_TOKEN`、`MESSENGER_PAGE_ACCESS_TOKEN`、`MESSENGER_GRAPH_API_VERSION`、`MESSENGER_PAGE_ID` | `MESSENGER_ALLOWED_USERS` |
| Google Chat | `ENABLE_GOOGLE_CHAT` | `GOOGLE_CHAT_OIDC_AUDIENCE`、`GOOGLE_CHAT_SERVICE_ACCOUNT_FILE` | `GOOGLE_CHAT_ALLOWED_USERS`、`GOOGLE_CHAT_ALLOWED_SPACES`、`GOOGLE_CHAT_ALLOWED_DOMAINS` |
| XMPP | `ENABLE_XMPP` | `XMPP_JID`、`XMPP_PASSWORD` | `XMPP_ALLOWED_JIDS` |
| Matrix | `ENABLE_MATRIX` | `MATRIX_HOMESERVER`、`MATRIX_USER_ID`、`MATRIX_ACCESS_TOKEN` 或 `MATRIX_PASSWORD` | `MATRIX_ALLOWED_USERS`、`MATRIX_ALLOWED_ROOMS` |

Telegram 與 QQ 群聊預設在機器人被點名時回覆。可用 `TELEGRAM_GROUP_MODE` 及 `QQ_GROUP_MODE` 選擇群聊模式。Telegram 的私測邀請與 QQ 的敏感話題審核沿用既有平台規則。選擇本機 Qwen3-VL 時，QQ 也使用同一個本機模型審核待發文字。

Teams、LINE、WhatsApp、Messenger 和 Google Chat 需要在平台端登記可達的 HTTPS webhook。Teams 本機預設為 `3978/api/messages`，LINE 為 `8081/line/webhook`，WhatsApp 為 `8081/webhooks/whatsapp`，Messenger 為 `8082/webhooks/messenger`，Google Chat 為 `8083/webhooks/google-chat`。若同時啟用 LINE 與 WhatsApp，可設定 `WHATSAPP_WEBHOOK_PORT=8084`，並將 HTTPS 代理轉發到對應埠。

# 桌寵的身分與長期記憶

桌寵以《樂園追放 -Expelled from Paradise-》2014 年電影中的安潔拉·巴爾扎克（アンジェラ・バルザック）身分回應。她在 DEVA 保安局任職，接受任務到地表追查 Frontier Setter，與地面調查員丁戈合作。角色的語氣由專案自行編寫，依對方本輪的語言交流，日語採簡短的第一人稱答覆。文字與日語語音使用同一套人格設定。[角色設定與資料](../services/core/chatbot/prompts/angela_2014.toml) · [Aniplex USA 電影介紹](https://aniplexusa.com/pdf/PR_11914_EXPELLED_FROM_PARADISE.pdf) · [授權作品角色介紹](https://sorewaterada.suparobo.jp/character/25.php)

## 人物模型

`./start` 會依序查找下列本機素材，最後使用專案內建的公開角色。

1. `assets/characters/05)アンジェラ・バルザック/アンジェラ・バルザック/アンジェラ.pmx`。保留原始資料夾及貼圖名稱。
2. `local_assets/Angela-Balzac.vrm`。

也可用 `./start --avatar "/path/to/character.glb"` 指定自有或有權使用的模型。GLB 或 VRM 的貼圖須內嵌於檔案。PMX 的貼圖與材質檔沿用原資料夾結構。

本機 Angela PMX 由かこみき製作，附帶規約要求複製、修改或再分發須先取得權利人許可。現有 VRM 的中繼資料也標記禁止再分發。這兩份模型與貼圖都由本機載入。 [第三方素材來源](../THIRD_PARTY_NOTICES)

## 電影資料

首次啟動真實 Core 時，記憶插件將六則附來源的劇情摘要及四個角色或世界觀概念建成 SENNMEM 資料庫。21 個 L1 入口透過硬連結指向 L2，四條探索邊與 11 條概念關聯連接人物、任務與事件。中文、日文與英文名共用同一來源。這六則涵蓋迪瓦生活、派遣、實體身體、沙蟲遭遇、與丁戈合作、New Arhan 駕駛員身分。每筆證據是專案編寫的摘要，資料來源欄可找到原介紹。

在桌寵內輸入 `/tei ディンゴ` 可以搜尋這套知識庫。`/memory_status` 顯示其事件和概念數。內建劇情以內容雜湊命名、建立在本機 `data/desktop/canon/`，新的設定會產生新的唯讀版本。桌寵預設只載入 `angela-2014` 作品資料，其他平台可繼續使用原先的知識庫與人格設定。[桌面接入口](../services/core/adapters/desktop.py) · [電影圖建置](../packages/plugins/memory/character_library.py)

## 使用者記憶

文字輸入與確認送出的日語逐字稿共用本機 `desktop:local:session:default` 身分與對話範圍。成功交付回覆後，記憶插件保留可歸屬到使用者原話的事件。不同身分或會話範圍只能讀取各自的私人對話。預設資料位於 `data/desktop/dialog/`。`/episodes` 列出當前身分的來源，`/forget_episode 來源ID` 撤回該來源與衍生記憶。`/clear` 只清除短期對話上下文。[對話證據與保留範圍](../packages/plugins/memory/dialog_backend.py)

例如，輸入「私のことはアオと呼んでください。」會從本人的直接陳述建立稱呼偏好。「私のことはアオと呼ばないでください。」會撤回該偏好。引述他人或臨時稱呼只保留事件。輸入「私の呼び名は何ですか？」可查詢現行稱呼。[日語稱呼辨識](../packages/plugins/memory/src/sennmem/dialog_encoding.py)

## 本機驗收

以兩個先後啟動的真實 Python Core 程序、同一個臨時資料目錄與本機 Qwen3.5-9B 驗證。第一個程序收到「私のことはアオと呼んでください。」時答「わかったわ、アオ。」並交付回覆。接著以 `/clear` 清除兩則短期訊息。重啟後詢問「私の呼び名は何ですか？」時，模型用日語確認對方指定的稱呼為「アオ」。另一回合詢問它自己的名字和職務，模型以日語回答アンジェラ・バルザック以及迪瓦保安局調查員。查詢地面調查搭檔時，本機 BGE-M3 的 PQ16 檢索成功從 `knowledge:angela-2014` 找回丁戈和 Frontier Setter 的來源記錄。

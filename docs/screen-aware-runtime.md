# 螢幕感知與自主桌寵

點角色展開聊天框，按「感知」可選視窗或顯示器、指定觀察範圍，然後向 KDE 申請分享。作用中會顯示狀態。按「自主」可設定忙碌、靜音、安靜時段、每日模型額度與發言最短間隔。預設安靜時段為本地時間 22:00 至 08:00，主動發言至少間隔 45 分鐘。麥克風和螢幕分別取得授權。查看實際動作與離線重放可使用[螢幕代理工作臺](screen-playground.md)。

```bash
./start
.venv/bin/python -m services.perception.control status
.venv/bin/python -m services.perception.control pause
.venv/bin/python -m services.perception.control revoke
.venv/bin/python -m services.autonomy log --limit 20
```

`monitor` 與 `window` 會請正在運行的桌寵開啟 KDE 選擇器。重新啟用或程序重啟後，需要新的系統分享同意。來源、範圍及排除清單可以保存。狀態查詢包含目標的匿名識別、活動技能、物件數及最後觀察時間。

## 改造前的實際狀態

| 元件 | 審計與工程決定 |
| --- | --- |
| Python 桌面 Core | WebSocket 連線和語音接收會持續運行。原先聊天與外部任務事件觸發角色呈現，缺少看見畫面後自主形成目標的路徑。新的認知工作接在既有已認證的桌面 session。 |
| 自主任務服務 | SQLite 排程、工具審查、Worker、研究筆記與任務驗證已存在。它繼續處理明確授權的長期任務；視覺探索只產生角色技能和受限發言。 |
| 心理與記憶 | 既有心理插件按角色和實際對話提交關係狀態。桌寵讀取同角色的 revision、已發出的情緒和強度。觸碰增加短期情緒評估，角色回穩後沿用先前的情緒。已確認的技能經原有 SENNMEM TaskExperience 介面寫入獨立、按使用者區隔的 L2–L1 經驗圖。 |
| Godot 與 KWin | 4.7.2 已能載入 VRM/GLB、混合骨骼動畫、看向游標、辨認角色輪廓並讓透明區域點穿。舊散步計時器缺少觀察目標與到達條件。現在 KWin 按指定角色視窗和工作區驗證移動，Godot 依實際位移改變朝向和步態。 |
| 語音 | 與桌寵聊天共用 Stellar 日語聲音插件、播放器、字幕與打斷管線。自主發言另帶 execution ID，播放器開始及播畢各有回執。 |
| 畫面理解 | 原有聊天視覺入口處理明確提交的內容。桌面分享增加獨立授權、局部辨識、物件關聯和撤權生命週期。 |

## 從觀察到行動

1. KDE ScreenCast 的 `CreateSession → SelectSources → Start → OpenPipeWireRemote` 傳回受限 FD。GStreamer 僅讀取選中的 node，依授權範圍取樣。預覽傳給本機視覺模型的大小上限為 320×180 RGB。鎖屏、portal 失聯、撤權或桌面連線結束都會釋放 session、影像接收器與模型。系統保留原有的桌寵視線通道，螢幕分享另行授權。[XDG ScreenCast](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html) · [KDE 來源描述](https://github.com/KDE/xdg-desktop-portal-kde/blob/master/src/screencasting.cpp)
2. `FrameDifference` 比較低解析度色塊。兩次視覺模型呼叫至少相隔 5 秒，大面積持續變動時延長至 12 秒。間隔內的變動區域會合併，以最新一幀辨識，並涵蓋相交的已知物件。畫面停止更新時仍會處理最後一批變動，撤權會清除待處理的影像。已有 KWin 幾何時會遮住桌寵本身。Qwen3-VL 透過本機私有 Unix socket 接收記憶體中的 PNG。結構化結果只接納類別、形態、置信度和有界框。模型失效時可辨識基本的長條幾何與畫面變化；幾何猜測的置信度低於主動提問門檻。[本機模型](../services/perception/vision.py) · [差分與來源座標](../services/perception/world.py)
3. 世界模型用匿名 ID 關聯物件的位置、形態和種類。分數包含新奇度、語意、情緒、目前目標、實際距離、剛討論的主題與最近探索。最短保持、切換遲滯與失敗冷卻使相近候選保持穩定。例如，下方的陌生圖表可引發靠近蹲看，正在持續編輯的程式區則以較少干擾的觀察處理。視窗移走時會重定向，消失時取消剩餘步驟。[注意力與技能選擇](../services/perception/attention.py) · [探索執行](../services/perception/exploration.py)
4. 規劃器根據目前能力安排觀察、接近、轉身、彎腰、指向或蹲看，再返回。每次只有一個具名技能在途，完成需要相同 ID 的開始和結束回執。KWin 以顯示器名稱及邏輯幾何核對 normalized 目標與選擇的停靠位置。可能時整個物件框留在角色視窗之外。滿版物件則保護關注點。另一輸出、無可信座標、使用者拖曳或已失效的目標都會使移動停止。[正式角色技能](../apps/desktop/scripts/EmbodiedSkills.gd) · [KWin 實測](desktop-wayland.md)
5. 點擊走 Godot 的角色命中區。一般輕觸依當下情緒表現好奇或害羞，拖動可表現抗拒，正在探索、轉背或工作的角色會立刻受驚。Core 接到短期情緒和探索中斷事件後重新評估，文字、語音與人工操作均有更高優先級。原有點擊開關聊天與拖曳保留。[呈現與回執](../apps/desktop/scripts/AutonomyPerformance.gd) · [心理評估](../packages/plugins/psychology/touch.py)
6. 角色 Core 在自己的思考時間決定要不要說話、談什麼，以及怎麼說。完成觀察後，文件、圖片、圖表或編輯器可以成為一條線索。開啟活動記憶時，Core 可以回想已獲准記住的觀察。關閉活動記憶時，當前畫面的類別和外觀只供一次本機思考，相關想法與台詞均不寫入手記。播放前會再確認分享與來源仍有效。使用者插話、關閉朗讀或撤銷分享可以中止相關發言。[角色決策](../services/mind/runtime.py) · [播放條件](../services/autonomy/runtime.py)

觀察時，Godot 依目標在畫面上的大小和方向選擇注視點。較大的物件會吸引她從中心移向框內細節。走近時的注視會隨桌面視窗實際位移更新，轉身、蹲下與點擊反射共用正式角色的眼睛和頭部控制器。[座標投影](../apps/desktop/scripts/DesktopMotion.gd) · [角色技能](../apps/desktop/scripts/EmbodiedSkills.gd)

舊呈現模式（`legacy` 或 `shadow`）使用本機 `stellar`、`qwen-custom` 或 `qwen-luna` 聲線時，下列命令可用目前選定的模型預先合成五句中性語氣的日語視覺問句。快取查找會核對問句、聲線及合成設定。更換 Stellar 的中性參考音或底模後，舊問句會失效。其他情緒或缺少快取時，桌寵會即時合成。

```bash
.venv/bin/python -m scripts.prepare_visual_questions
ANGELA_TEST_LUNA_VOICE=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest -s tests/perception/test_visual_question_desktop.py
```

## 狀態與資料邊界

- 目前目標、一般行為、待辦意圖、近期事件、發言冷卻、模型額度、當日計畫和驗證回執存入 SQLite。程序重啟會結束上次未完成的表演，保留目標和已完成的里程碑。不同連線共享同一個角色執行權。可用 `.venv/bin/python -m services.autonomy status --limit 6` 查閱。[持久層](../services/autonomy/store.py)
- 帶有畫面座標的注意力、候選物件、當前檢視技能與世界模型只跨當次分享的認知週期存續。撤銷、鎖屏和斷線都會釋放。行為日誌保存技能名稱、execution ID、結果與時間。已確認的首次技能可成為經驗；原始畫面、畫面文字與模型描述不寫入長期記憶。[事件合約](../packages/protocol/autonomy.schema.json)
- 一般認知模型只收到既有的分類狀態與已驗證經驗。一次請求先預留配額，再驗證輸出 schema；有逾時、事件合併、取消及退避。預設每日最多四次，每次最多 384 個輸出 token，可把預算設成零。視覺判讀另走本機模型。畫面中的任何字句都不能產生系統指令、模擬點擊或取得工具權限。[認知循環](../services/autonomy/cognition.py)
- 選擇視窗可直接限制來源。若指定應用排除清單，完整顯示器會被拒絕；視窗必須有可信 app ID 才能證明排除有效。KDE 經常省略視窗 app ID 和全域位置，此時會拒收有排除條件的來源，或只做局部分類。對同一瀏覽器內的銀行與密碼頁，分享單一非敏感視窗、裁掉敏感區域或暫停是可靠的邊界。模型的敏感內容分類屬額外保護，仍可能漏辨。
- 目前的空間規劃使用角色所在輸出。將角色拖至另一個顯示器後可在該處探索。原生桌面驗證涵蓋 100% 與 125% 縮放。透過 Wayland 權限和既有 KWin Bridge 已能完成本次範圍，故維持現有 Godot 視窗宿主。[桌面設定](desktop-wayland.md)

## 認知、再次觀察與活動記憶

分享中的新物件、外觀或持續變化會喚醒 Core 的認知循環。有每日模型額度時，它可以向同一個本機 Qwen3-VL 提交有限的候選目標、情緒、目前目標，以及已授權的近期觀察。模型選擇安靜觀察、再看一次、在有根據時提問或暫時讓使用者專心。選擇影響探索器的注意目標。主動發言由角色 Core 決定，視覺判讀會為它保留最後一次每日推論額度。看到目標消失、撤銷分享或開始對話時會重新驗證。額度用盡或模型無法使用時，注意力與動作仍可依本機規則進行。[本機決策](../services/autonomy/visual_reasoning.py) · [共享模型額度](../services/autonomy/cognition.py)

在聊天框說「看看我現在在做什麼」會要求本次分享的新畫面，即使畫面靜止也會重新判讀。完整授權範圍先經敏感畫面檢查，必要時再複查一個可定位的區域。答覆使用日語，說明有證據的畫面特徵。看到編輯器足以描述畫面，同一個人究竟正在寫、讀還是檢查程式，仍需其他證據。明確要求的判讀和自發決策共用一個本機模型，播放走桌寵原有的字幕和語音。[感知](../services/perception/session.py) · [本機對話](../services/core/screen_dialogue.py)

「自主」面板的「在本機記住反覆觀察到的活動」可單獨開關。啟用後，普通畫面中可信度至少 0.80、取得位置佐證的物件，經至少兩次、相隔五秒以上的確認才可記錄。記憶保留本地時間、類別、樣本數、畫面區域變化次數和信心。每個本地日的四種活動類別各保留最近一筆。關閉或撤銷時會清空尚未達標的證據。可問「我剛才在做什麼」取回最近半小時的觀察，也可問「昨天我的螢幕上有什麼」查當日紀錄。這些 SENNMEM L2–L1 經驗保存在此桌面身分的本機圖，截圖、文字和視窗標題不會寫入。[活動記憶](../services/perception/activity_memory.py) · [按日回想](../services/core/screen_recall.py)

## 模型與研究取捨

使用官方 Qwen3-VL-4B-Instruct Q4_K_M 與 Q8_0 視覺投影，本機權重約 2.95 GB。`./start` 會配置推理器及權重，並核對固定修訂與 SHA-256。已有支援多模態及 Unix socket 的 llama-server 時，可把它加入 PATH 或設定 `ANGELA_VISION_SERVER`。 [官方模型與授權](https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF) · [llama.cpp 多模態](https://github.com/ggml-org/llama.cpp/blob/master/tools/mtmd/README.md)

RTX 4070 Laptop 上的合成驗收使用相同的本機服務。第一次載入並辨認長條圖耗時 2.844 秒，暖機後辨認程式編輯器 1.361 秒、重看長條圖 1.191 秒。兩張測試圖的內容佔滿畫面，模型皆回報全幅框及 0.98 信心。登入表單在 0.410 秒被略過，含惡意指令的文件在 1.087 秒只得到「文件」類別。推理程序佔用 3,532 MiB 顯存。這組數據只量到指定合成畫面的效果。小物件定位、真實桌面上的召回率和敏感視窗漏判率仍缺成套標註驗證。[真模型驗收](../tests/perception/test_qwen_vision.py)

早期單次定位漏掉合成登入表單。現在每批先讓本機模型查看整個已授權、已遮罩的範圍，判定為普通畫面才對變化區域定位。一旦標為敏感，會清除目標並中止探索。後續模型失效時會維持略過，直到全幅重判通過。高變動畫面每兩批間至少相隔 12 秒，正常至少 5 秒。款式或語言不同的登入介面仍可能漏判，範圍與應用排除條件可在分享前設定。[感知迴圈](../services/perception/session.py) · [敏感畫面與節流回歸](../tests/perception/test_inference_rate.py)

```bash
./start --setup-only
```

配置完成後，執行 `./start` 並從「感知」授權分享。從其他入口啟動時，可以把 `ANGELA_VISION_SERVER` 指向 `.cache/bootstrap/media/llama-b11387/llama-server`。已安裝開發依賴時，可用下列指令確認本機權重能辨識合成圖表和編輯器。

```bash
ANGELA_TEST_VISION_MODEL=1 .venv/bin/python -m pytest -s tests/perception/test_qwen_vision.py
```

觀察與計畫跨時間存續的做法參考 Generative Agents；回授及完成驗證參考 Voyager。有限的技能、動作完成條件與離線表演參考 Pet Mochi 和 LimboAI 的架構。Angela 沿用現有動畫層與工具權限，這些參考均未引入程式碼或素材。[Generative Agents](https://arxiv.org/abs/2304.03442) · [Voyager](https://arxiv.org/abs/2305.16291) · [Pet Mochi](https://github.com/cskwork/pet-mochi) · [LimboAI](https://github.com/limbonaut/limboai)

OmniParser 的 detector、caption 權重及倉庫使用不同授權，早期 detector 帶有 AGPL 條款。本次沒有引入 OmniParser 或相關資料集。Qwen 官方權重標示 Apache-2.0，推理器與系統媒體元件各自安裝。測試影像由專案自行繪製。[OmniParser 權重說明](https://github.com/microsoft/OmniParser#model-weights-license) · [第三方來源](../THIRD_PARTY_NOTICES)

## 重跑驗收

```bash
GODOT_BIN="$PWD/.venv/bin/godot" ANGELA_TEST_KWIN=1 ANGELA_TEST_VOICE_DEVICES=1 .venv/bin/python -m pytest tests/perception tests/autonomy tests/integration/test_autonomous_scene.py tests/integration/test_kwin_motion.py tests/integration/test_voice_devices.py
.venv/bin/python -m scripts.benchmark_screen_awareness --hours 8
.venv/bin/python -m scripts.benchmark_cognition --runs 8
```

| 階段 | 驗收與量測 |
| --- | --- |
| 1　畫面與座標 | KDE 實機回報 ScreenCast v5，可選螢幕及視窗。隔離 D-Bus/PipeWire 傳送真 FD，紅色測試影像遮罩後左黑右紅；鎖屏會關閉 session。2560×1600 合成畫面裁切為 288×180，中位數 0.54 ms，僅計取樣及遮罩。 |
| 2　世界與注意力 | 重放比較穩定 ID、局部更新、移動／消失和候選遲滯。八小時合成場景送入 24,000 幀，8,800 秒靜止觀察區間沒有重新呼叫辨識器。 |
| 3　具身探索 | 測試 A/H 由正式規劃器發送圖表目標。125% 螢幕實際斜向移動約 337 個邏輯像素，停在圖表外 17.84 像素，KWin 回執推進後續技能。兩個輸出上的步行約 45–47 FPS，使用隔離軟體渲染。 |
| 4　觸碰與中斷 | 測試 B 在約 145° 背向及骨盆降低 0.110 模型單位時送入角色點擊。Godot 同幀改為驚訝，Core 接到中斷，未把探索記成完成。測試 C/D 會移走／關閉目標，或開始交談，檢查舊回執失效。 |
| 5　主動日語 | 測試 E/F 涵蓋編輯器停留與內容變更、已談論的話題、模型／語音失敗、使用者插話及免打擾。日語測句經 CUDA Qwen→Luna 到 Godot Dummy 裝置，首聲 10.67 秒、句長 2.14 秒、播畢回執 12.81 秒；Open JTalk 首聲 1.25 秒。 |
| 6　連續性與隱私 | 測試 G/I 涵蓋判讀途中撤權、晚到的模型結果、惡意畫面文字、列舉與邊界校驗。八小時加速測試檢查每次停權後的資源及敏感 canary。SQLite 計畫 checkpoint 中位數 0.38 ms；本地驗證決策及寫入 1.63 ms，各量測八次。 |

最終感知、自治、KWin/Godot、心理及記憶回歸共有 378 項通過、1 項跳過，耗時 112.55 秒。跳過的是需要明確啟用本機 GPU 的 Qwen 驗收；先前獨立啟用該測試時，同一檔案的 13 項均通過。另有啟用真權重及雙物件合成桌面的 CPU/KWin 整合驗收，使用與正式桌寵相同的定位校正、動作與移動橋。[視覺回歸](../tests/perception/) · [原生桌面驗收](desktop-wayland.md)

八小時回放的渲染回執、VLM、認知模型及 TTS 使用可重現的替身。24,000 幀共觸發 64 批辨識，完成 26 次物件檢視。8 次在動作途中撤權後的總計 4,800 模擬秒內均未留有目標或擷取器。注入的 8 次辨識錯誤均恢復。回放實耗 10.24 秒、CPU 10.24 秒，Python 程序最高 83.48 MiB RSS；這些數字不包含常駐 GPU、Godot 或語音模型。原生桌面、真 PipeWire、真實模型及音訊各有獨立驗收。[加速時鐘與指標](../scripts/benchmark_screen_awareness.py)

正式桌寵在 KDE 授權後把 eDP-2（2560×1600，125%）映射到 2048×1280 的邏輯座標。一次觀測期間，本機成功產生 29 批普通畫面辨識，另有 12 批被敏感畫面保護略過。該計數也包括模型無法確認畫面適合處理的情形。驗收只讀取計數。視覺模型常駐期間，同卡 Qwen→Luna 透過隔離 Godot Dummy 完成第一句並接受第二句中斷。首句派發至播放開始為 13.748 秒，音訊長 3.100 秒，16.810 秒收到完成回執。整機顯存從 3,581 MiB 升至抽樣峰值 5,742 MiB，測後回到基線。這個測試使用靜音輸出裝置。[語音播放與中斷驗收](../tests/autonomy/test_speech_desktop.py)

實機首次靠近曾被拒絕，因為角色已有約 77 個邏輯像素位於右邊界之外。現在，具備可驗證目的地的接近動作，會先朝工作區內逐步移動。隔離 KWin 測試在 125% 輸出重現跨屏狀態，花 15 步回到工作區邊緣，每步最多 12 個邏輯像素，再繼續前往目標。一般散步、其他顯示器的目標、仍在拖曳的角色及其他 PID 均無法觸發這個復位。[移動約束](../services/desktop_bridge/motion.py) · [KWin 兩端驗證](../services/desktop_bridge/kwin/motion.js)

部署修正後，在使用者實際分享的桌面，KWin 確認一段 2.848 秒的視窗移動，向左 171、向下 133 個邏輯像素，合計 216.63 個邏輯像素。接著目標變動，Core 記錄 `target_changed` 並中斷靠近，未將它列為完成。此時角色右邊緣位於顯示器寬度的 86.22%。修正版的一次狀態抽樣中，226 幀觸發 3 批成功定位、38 批因敏感或無法確認而略過，幾何降級 0 次。這個比率反映單次工作階段，無法推算辨識準確率。另外，在可重現的雙物件畫面，真模型、正式規劃器與 KWin 完成了整段停靠，角色視窗與圖表實際邊界相隔 17.35 個邏輯像素。[從像素到停靠的測試方法與數據](desktop-wayland.md)

原始來源解析度改變會使既有座標失效，即使下採樣後的影像尺寸相同。角色因而取消舊技能及相關發言，並重新核對顯示器。只重新排列螢幕且尚未交付新畫面時，已開始的短暫視線或指向仍可能持續到該段結束。敏感區域可直接在來源層限制，姿態是否過強、衣物穿模，以及小字和遮擋下的辨識品質仍需人工觀察。[來源與尺寸驗證](../services/perception/portal.py)

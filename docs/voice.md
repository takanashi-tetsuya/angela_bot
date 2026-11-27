# 桌面語音對話

一般啟動使用文字輸入。聊天面板的「朗讀」預設開啟，Angela 會按已配置的聲線朗讀日語，播放時同步顯示字幕和嘴型。自主發言遵循原有的自主模式、靜音及安靜時段設定。

## 實驗麥克風輸入

從專案目錄啟動本次實驗工作階段。

```bash
./start --experimental-microphone
```

這個參數讓桌寵提供麥克風控制。點一次才會開啟裝置並持續聆聽，再點一次停止。預設辨識中文，也可在收音前選擇日語或自動辨識。重新以 `./start` 一般啟動即停用整個輸入功能。「朗讀」偏好獨立儲存。

說話時，聊天面板會顯示可修訂的暫定轉寫。停頓約 520 毫秒後送出該輪發言，最終文字加入聊天記錄。Angela 每合成好一句日語就能開始播音。角色旁的字幕隨實際播放開關，聊天框可以保持收起。打字時的朗讀預設開啟，取消「朗讀」後會保留偏好。開啟麥克風時會暫時啟用朗讀，關閉後回到先前選擇。

收合聊天時，角色旁先顯示「聽到」與本輪辨識的文字。收到聊天模型的日語回覆就顯示「準備朗讀」與回覆開頭，第一句播出時才換成跟隨聲音的字幕。音量指示使用對數刻度，安靜房間內的輕聲說話也看得到變化。

麥克風在辨識、思考與朗讀時保持聆聽。連續四個 20 毫秒音框偵測到明顯人聲後，桌面端停止當前聲音、字幕及待播語句。當喇叭與背景同時出聲，而獨立人聲證據較弱時，桌面端會多觀察至 180 毫秒。最近 240 毫秒的音訊會送進辨識，保留句首。Godot 以 Angela 自己的輸出波形比對麥克風，抑制揚聲器漏音。房間殘響和喇叭失真會影響辨識。連續四秒收到近乎靜音的資料時，按鈕顯示「無聲」，可在 KDE 音量面板確認輸入裝置和靜音狀態。單次連續發言滿五分鐘即送出，停頓後可繼續。單輪朗讀上限為 120 秒，完整回覆保留在聊天記錄中。

收音開始時會在前 160 毫秒估計環境音量。聆聽期間以最近 400 毫秒內較安靜的音框更新門檻。原先固定的最低 RMS 0.014（約 −37 dBFS）在低音量的中文問句測試中漏掉了整句。改為自適應門檻後，私有 PipeWire 的 0.010 RMS 峰值問句完成了轉寫，第二輪在日語播音中插話也成功開啟新對話。[收音與回音比對](../apps/desktop/scripts/VoiceCapture.gd) · [裝置回歸](../tests/integration/test_voice_devices.py)

在風扇聲或輸入偏移明顯的房間，Godot 會先對偵測訊號套用 120 Hz 高通。可取得 WebRTC VAD 時，參考它的語音判定；桌面也能以音高週期、音節強弱和近期環境音量決定是否開口。句尾保留約半秒，這段時間的背景波動與說話音量下降可用來辨認已停頓，並更新下一句使用的環境門檻。送往 Whisper 的 16 kHz PCM 保留原始音訊。可用 `ANGELA_TEST_VOICE_NOISE=1` 驗證持續風扇聲，或用 `ANGELA_TEST_VOICE_NOISE=step` 驗證由安靜切換成風扇聲。[裝置測試](../tests/integration/test_voice_devices.py)

Luna 的日語子音曾連續四個音框觸發插話。Godot 現在先對喇叭與麥克風各自濾波再降低取樣率，用母音等可比對的波形估算裝置延遲與回音增益。遇到低頻成分很少的嘶聲時，在該延遲附近比對每 3 毫秒的全頻能量；此額外判定最多沿用最近 240 毫秒的波形比對結果。測試可用 `ANGELA_ECHO_TEST_WAV` 指定一段本機合成的單聲道 PCM16 WAV，重播成不同時脈的揚聲器及麥克風訊號。[回音判定](../apps/desktop/scripts/VoiceEchoGuard.gd) · [Godot 複現測試](../tests/integration/godot_live_mic_probe.gd)

Whisper 按錄到的長度分配編碼視窗。短句的暫定轉寫可用較小視窗，最終轉寫保留至少 1,024 個 20 毫秒位置，完整長句可用 1,500 個位置。本機原版辨認三份約三秒的中日語合成音需 4.5～4.7 秒，調整後 small 模型使用八條 CPU 執行緒耗時 1.7～1.8 秒。測試只涵蓋固定語料。私有麥克風的兩輪裝置測試，從 Godot 送出句尾事件到收到最終文字耗時 1.83～1.92 秒。[本機辨識](../services/voice/asr.py)

在專案目錄執行 `.venv/bin/python -m services.perception.control voice-status` 可檢查 `experimental_microphone`（本次是否提供實驗功能）與 `microphone`（目前是否開麥）。一般模式下兩者均為 `false`。實驗模式的 `turn` 另記錄發話進度、句尾至最終辨識、第一筆回覆文字與播放器開始播放的毫秒數。這些診斷只保存在當次連線的記憶體。實際喇叭輸出的計時另由獨立裝置測試量測。

語音聊天沿用現有的記憶、心理狀態及日語輸出審核。一般口語交談優先使用配置的快速模型，對需要資料依據的問題保留相應的檢索。螢幕分享進行時，辨識及合成期間會推遲新的視覺模型推理；語音工作完成後處理最新的授權畫面。

### 從桌寵按鈕到喇叭的驗收

以私有 PipeWire 建立一對虛擬裝置，將 Angela 的喇叭聲回送測試麥克風。從收合的 Godot 桌寵點開麥克風，先以低音量問姓名，再在日語回答中用第二句中文詢問是否聽得見。兩輪都使用本機 Whisper、正式聊天服務、Qwen 及附件中的 Luna。第二次回答完整播完後回到聆聽，持續半秒後才關閉麥克風。測試另檢查兩次收音、兩次對應的轉寫、日語字幕及兩次實際抵達虛擬喇叭的音訊。

下列時間起算於 Godot 送出句尾。自然說完後還有約 0.52 秒的發話結束判斷。模型負載及回答內容會影響等待時間。

| 固定驗收輸入 | 收到最終辨識 | 收到日語回覆文字 | 虛擬喇叭偵測到聲音 |
| --- | ---: | ---: | ---: |
| 輕聲問「你好，你叫什麼名字？」 | 2.08 秒 | 7.70 秒 | 13.51 秒 |
| 插話問「你好，你能聽見我的聲音嗎？」 | 2.42 秒 | 5.83 秒 | 11.72 秒 |

執行下列指令可重跑這項驗收。測試使用合成問題和臨時聊天資料，並將指定問句送往專案配置的聊天服務。[裝置驗收程式](../tests/integration/test_voice_devices.py)

```bash
ANGELA_TEST_VOICE_DEVICES=1 ANGELA_TEST_VOICE_CONVERSATION=1 .venv/bin/python -m pytest -s tests/integration/test_voice_devices.py
```

## 主動發言

聊天面板的「自主」可調整自主模式、靜音、忙碌、安靜時段、發言最短間隔和每日模型呼叫上限。設定自主活動不會開啟麥克風。關閉「朗讀」也會停止主動語音。安靜時段使用本地時間，支援跨午夜，起訖相同代表全天安靜。

預設模式下，Angela 的角色 Core 決定是否開口、話題和日語台詞。她可以接續先前的對話或談自己的想法。看到畫面、你回到桌面或任務完成，也都可以只留作觀察。Core 將這次選定的台詞與情緒交給語音插件即時合成。開始合成前，Core 會確認發言的重要性、KDE 的勿擾狀態與冷卻時間。無法取得系統勿擾狀態時會保持安靜。預設相隔至少 45 分鐘，重啟後仍沿用先前的發言時間。使用者開口、鍵入文字或拖曳角色會打斷主動發言。字幕和嘴型沿用對話的播放時鐘，只有播放器真正開始並播完才記為完成。主動發言不會在聊天記錄中產生虛構的對話。[主動語音政策](../services/autonomy/speech.py) · [測試](../tests/autonomy/test_speech_desktop.py)

以「ひと息つきましょうか。」單次實測，Open JTalk 從發言要求到 Godot 首次回報播放為 1.25 秒，句長 2.12 秒，3.23 秒收到播畢回執。CUDA Qwen 加本機 Luna RVC 分別為 10.67、2.14、12.81 秒。兩條路徑都使用真實模型與 Godot 的 Dummy 音訊裝置，計時止於裝置播放時鐘。

## Angela 日語聲線

新 clone 的 `./start` 會準備 Qwen3-TTS-12Hz-0.6B-CustomVoice，並用套件內的 Luna `.bin` 聲線向量做直接合成。已有完整 Stellar 聲音包時，`./start` 會沿用該包。兩種後端皆可用 `ANGELA_TTS_BACKEND` 或本機語音設定指定。

在已準備好的專案根目錄執行 `./start`。桌寵連線並啟用朗讀時會檢查本機聲音包的清單與檔案。第一次發言才校驗模型內容並執行推理。若缺少資源，聊天框會顯示語音錯誤，文字對話仍可使用。

Core 的心理規劃器為本輪選擇 Angela 自己的情緒。省略情緒、規劃逾時或走本機快速回覆時，本輪從中性開始。主動分享使用寫下該想法時記錄的情緒，舊手記預設中性。舊呈現模式的固定台詞依事件選擇語氣，例如歡迎回來用開心，提醒休息用輕聲，預製的視覺問句用中性。每一段文字、情緒和強度一起交給語音插件。播放器依同一段表演資料控制臉部，以最終 PCM 的播放位置同步嘴型與字幕。

| Core 情緒 | 聲音包設定 |
| --- | --- |
| `happy` | 參考音 `Session005_AFsR`、happy LoRA 強度 1.0、種子 42 |
| `sad` | 參考音 `SecretLast_PJSg`、sad LoRA 強度 0.5、種子 135 |
| `neutral`、`angry` | 各自的參考音、種子 135 |
| `soft`、`excited`、`surprised` | 各自的參考音、校準的 LoRA 強度、種子 135 |

`relaxed` 對應 `soft`，`curious` 與 `confused` 對應 `surprised`。表演強度為零時選用中性聲線。試聽預設跟隨桌寵設定。可用你確認的同一句日語比較兩種情緒。

```bash
.venv/bin/python -m services.voice.preview '窓の外を見て。雪が降っているわ。' --emotion happy --output angela-happy.wav
.venv/bin/python -m services.voice.preview '窓の外を見て。雪が降っているわ。' --emotion sad --output angela-sad.wav
```

在驗收機器上，第一條命令的 WAV SHA-256 為 `9d2b29aa9b37d59d4b5b1af01604a8bd86831ccb1436fe74781789bea9ff730c`。此數值對應整句與本機推理環境。桌寵會依串流句界分段生成，並可裁去首尾過長的近靜音。

#### 插件接口與檔案

Core 透過 `load_voice()` 取得插件。`SpeechRequest(text, language, emotion, intensity, seed=None)` 是不可變的單段請求。`await plugin.synthesize(request)` 回傳 24 kHz 單聲道 PCM16 WAV。取消等待會終止並回收該段的推理程序。`status()` 提供可用性、版本或缺少的資源，`performance(request)` 提供實際選定的語氣與種子。[語音協定](../packages/protocol/contracts/voice.py) · [插件實作](../packages/plugins/voice/__init__.py)

```text
packages/plugins/voice/         插件、音訊驗證與推理程序
local_assets/voice/stellar/
  manifest.json                 版本、相對路徑、SHA-256、逐字稿、強度與種子
  base/                         Qwen3-TTS 0.6B Base 與語音 tokenizer
  adapters/                     五組情緒 LoRA
  references/                   七段原聲
  runtime/                      獨立 Python、PyTorch、Qwen 與依賴版本
```

搬移至相容的 Linux x86-64 主機時，完成 README 的桌寵安裝，再將整個 `local_assets/voice/stellar/` 原樣複製到新專案的相同位置。模型與 runtime 合計約 8 GiB。這個私人目錄由 Git 忽略。日常啟動直接執行 `./start`。

若需要從本機訓練資料重新匯出，使用下列一次性命令。工具會從原本可工作的訓練環境複製已核對版本的推理依賴、參考音和權重，完成後才把新目錄放到指定位置。目標須為尚未存在的目錄。已部署的桌寵直接讀取匯出結果。

```bash
.venv/bin/python -m scripts.prepare_stellar_voice /path/to/output/stellar_neutral/emotions_v1 --output /path/to/new/stellar
```

執行中的桌寵可用 `.venv/bin/python -m services.perception.control voice-status` 查詢。`configured_backend` 與 `plugin` 顯示設定及資源狀態。`last_audio_sent` 記錄傳送給 Godot 的音訊，`last_audio_played` 在 Godot 播放時鐘開始走過該段後更新，包含來源、取樣率、當段情緒、強度、Stellar 語氣和種子。這些診斷只保存於該次連線。

### Luna RVC 聲線

選用 `qwen-luna` 時，桌寵從當輪的 `avatar.behavior` 取得情緒與強度，以 Qwen CustomVoice 的 Ono Anna 女聲說出回覆，再用 LunaJP RVC v2 將同一段語音轉成 Luna 音色。RVC 使用附件內的模型及 FAISS 檢索索引，RMVPE 從 Qwen 輸出擷取音高。最終的 40 kHz 波形同時供播放及嘴型計算。中途關閉朗讀會取消當前語音工作。

日語 `qwen-luna` 朗讀沿用試聽時 Qwen 的取樣種子 42。在這台機器上，以中性情緒重新合成「準備はできたよ。一緒に行こう。」得到與原試聽檔逐位元相同的 WAV，共 152,800 個樣本。桌寵連線時可執行 `.venv/bin/python -m services.perception.control voice-status`。最近一段音訊獲得桌寵接收回執後，`last_audio_sent` 會列出來源、後端與採樣率。一般聊天使用此設定時可看到 `chat`、`qwen-luna` 及 40,000 Hz。

本階段是 Luna 試聽基底。附件只有模型權重與索引，電影對白、演員參考錄音和後續校準集仍待取得。素材留在本機的 `local_assets/voice/`。[Qwen C 推理引擎](https://github.com/gabriele-mastrapasqua/qwen3-tts) · [官方 0.6B CustomVoice 權重](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice) · [RVC 安裝與模型驗證](luna-rvc.md)

### 對照試聽

從專案根目錄執行以下指令。它會保存兩個同源 WAV。第一個是 Luna 轉換結果，第二個是實際交給 Luna 的 Qwen 波形。換成 `--emotion neutral` 或 `sad` 並指定新檔名，可以對同一句話比較韻律。只想聽女聲基礎合成可選 `--voice qwen`，省略 `--source-output`。同一句話與種子便於比較；不同裝置或引擎版本仍可能有數值差異。

```bash
.venv/bin/python -m services.voice.preview '準備はできたよ。一緒に行こう。' \
  --voice luna --language ja --emotion happy --intensity 0.75 --seed 42 \
  --output luna-happy.wav --source-output qwen-happy.wav
```

`--language` 可選 ja、zh、en。開心、悲傷、生氣和驚訝使用上游發佈的情緒向量；好奇與困惑借用驚訝，放鬆使用較慢的中性聲線。此 0.6B 配置的非零強度會選擇對應情緒，並按強度微調語速；零強度回到中性。可用 `--index-rate` 單獨比較檢索混合的影響。調整附件音色時，先用同一句 Qwen 波形比較音色、齒音、尾音、音高走勢與咬字，再決定是否更動基底。

若要在完全相同的輸入上比較兩個索引權重，可沿用上一步保存的 WAV，直接重跑轉換。

```bash
.venv/bin/python -m services.voice.preview --voice luna --from-wav qwen-happy.wav \
  --index-rate 0.35 --output luna-happy-index035.wav
```

本機驗收使用 `local_assets/voice/previews/` 下的試聽檔。日文同句的 Luna 中性、開心、悲傷輸出分別為 3.82、3.30、4.04 秒，中文開心版為 3.08 秒。9 份試聽中有 7 份日文、2 份中文，含不同情緒、Qwen 原聲和索引對照，皆通過本機 Whisper 詞句核對，均無數位削波。中文檔保留作先前的跨語言路由與音質測試。這次沿用現有模型權重進行推理，沒有重新訓練。各檔的雜湊、轉寫、基頻與音量記在同目錄的 `qa.json`。角色相似度與情緒表演仍需試聽判斷。

Luna 的測試設定採 CUDA BF16 合成，其 CPU 路徑採 INT8。RTX 4070 Laptop 上曾測得實驗性 fused INT8 路徑輸出可播放的 WAV，但辨識不到指定台詞，因此 CUDA 沿用已驗證的 BF16 設定。

啟用麥克風對話時，桌寵會預載 Luna、HuBERT 和 RMVPE。同一段對話的各句共用一個本機轉聲程序，關閉麥克風或斷線時釋放。預熱使用合成音調，不讀取麥克風。Qwen 仍需先產生一段可朗讀的日語，再交由 Luna 轉聲。

實測四句日語、每句兩個生成種子，原始 Luna 音檔開頭有 470～870 毫秒的近靜音。例如「アンジェラよ。」原始音檔的前 550 毫秒都沒有可聽字音。桌寵播放前會除去過長的首尾靜音，首音前保留兩個口型影格（80 毫秒），尾音後保留四個影格。句中停頓與保留下來的 PCM 樣本維持原樣，字幕和嘴型沿用同一個播放時鐘。[播音裁切](../services/voice/desktop_audio.py)

以「今、聞こえているわ。」測量，舊路徑的 Qwen 合成耗時 3.89 秒，單次 Luna 轉聲耗時 7.87 秒。新版預熱耗時 5.52 秒，之後三次 Luna 轉聲耗時 0.29～0.34 秒。三次 Qwen 加轉聲的總耗時為 3.71、8.20、9.92 秒，這段時間不含辨識、聊天模型及播放器緩衝。測量時 Qwen3-VL 與 Luna 分別常駐 3,532 MiB 及 678 MiB 顯存。另一次把預熱與合成較長的日語測句同時啟動，8.42 秒產生可播放音訊。用固定種子比對原本的轉聲程序，該句的 201,600 個樣本逐點相同。[Luna 轉聲與工作程序生命週期](../services/voice/rvc.py) · [回歸測試](../tests/integration/test_luna_rvc.py)

### 舊版 Qwen 與 Luna 的安裝及後端切換

工作副本使用引擎修訂 `ef339be58a778b062e1c14382347964552eae007` 與 Qwen 官方模型修訂 `85e237c12c027371202489a0ec509ded67b5e4b5`。另一台 Linux 主機可先安裝 C 編譯器、make 與 OpenBLAS 開發標頭，在專案根目錄按下列方式建立本機推理快取，再依 RVC 文件安裝轉換環境。上游預設下載腳本會取得當時的官方模型；重建本次測試請使用上列模型修訂。引擎的 `presets/emovoice` 需要和執行檔一起保留。

```bash
git clone https://github.com/gabriele-mastrapasqua/qwen3-tts .cache/voice/qwen3-tts
git -C .cache/voice/qwen3-tts checkout ef339be58a778b062e1c14382347964552eae007
make -C .cache/voice/qwen3-tts blas
(cd .cache/voice/qwen3-tts && bash download_model.sh --model small)
```

本機的 `local_assets/voice/profile.toml` 選擇語音後端，可用 `ANGELA_TTS_BACKEND` 覆蓋。Stellar 使用聲音包內的獨立 Python，會自行選擇 CUDA 或 CPU。使用 Qwen 原生執行檔時，`qwen_device` 和 `ANGELA_QWEN_DEVICE` 控制推理裝置。

| 後端 | 聲線與情緒來源 | 推理輸出 |
| --- | --- | --- |
| `stellar` | Angela 日語原聲參考、五組情緒 LoRA 與試聽訂正對應 | Qwen Base，24 kHz |
| `qwen-custom` | 指定的 0.6B CustomVoice 與日語說話者向量 | Qwen 單次合成，24 kHz |
| `qwen-luna` | Qwen 預設女聲、EmoVoice、附件的 Luna RVC 模型與索引 | 合成後轉聲，40 kHz |
| `qwen-luna-direct` | 用日語 Luna 教師音訊學得的聲線與情緒向量 | Qwen 單次合成，24 kHz |
| `qwen-luna-trained` | 前一版日語 Luna 聲線向量、上游通用情緒方向 | Qwen 單次合成，24 kHz |
| `qwen` | Qwen 預設 Ono Anna 女聲與其上游情緒向量 | Qwen 單次合成，24 kHz |
| `system` | 本機系統語音引擎 | 使用系統聲線 |

新情緒適配器的訓練、獨立試聽和速度驗收見[日語 Luna 直接合成實驗](luna-direct.md)。實驗可以從文字試聽，不需要開啟麥克風。

```toml
backend = "stellar"
stellar_model_dir = "local_assets/voice/stellar"
```

`ANGELA_STELLAR_MODEL_DIR` 可覆蓋上述目錄。讀取相對路徑時以專案根目錄（或指定的 `ANGELA_HOME`）為準。若使用舊的 `qwen-custom`，可分別設定 `ANGELA_QWEN_CUSTOM_MODEL` 和 `ANGELA_QWEN_CUSTOM_SPEAKER` 指向 CustomVoice 模型與說話者向量。

## 本機依賴

一般模式只需配置選用的語音**輸出**引擎。Qwen 與 Luna 的設定見上節。使用系統聲線時，Debian 或 Ubuntu 可安裝 `open-jtalk`、`open-jtalk-mecab-naist-jdic`、`hts-voice-nitech-jp-atr503-m001` 及 `espeak-ng`。`ANGELA_JTALK_DICTIONARY` 與 `ANGELA_JTALK_VOICE` 可指定已取得使用權的本機詞典和聲線。[Open JTalk](https://open-jtalk.sourceforge.net/) · [授權與歸屬](../THIRD_PARTY_NOTICES)

`./start` 會重用 PATH 或虛擬環境內的 `whisper-cli`，缺少時編譯固定版本，並配置多語 small、tiny Q5_1 權重。可用 `ANGELA_WHISPER_MODEL` 指定其他多語 GGML 模型。Core 收到已啟用的麥克風發話事件時才載入辨識流程。 [收音工作階段](../services/core/desktop_microphone.py) · [Whisper 模型](https://huggingface.co/ggerganov/whisper.cpp)

## 音訊與同步

Godot 在使用者開啟麥克風後才開啟系統輸入裝置。混音執行緒在靜音匯流排保留兩秒緩衝，桌寵降低待機幀率時仍可收取波形。偵測到發話後，16 kHz 單聲道 PCM 以每包 100 毫秒經本機已驗證的 WebSocket 持續傳送。辨識服務從記憶體將波形交給 whisper.cpp 的標準輸入，使用有界視窗產生暫定與最終轉寫。關閉麥克風或桌寵斷線會清空本機緩衝並釋放輸入裝置。辨識好的文字交給一般聊天服務，適用同一套模型傳送和對話儲存設定。麥克風音訊和合成波形不會寫入記憶庫。

播放端以本機音訊裝置的播放位置、混音時差和輸出延遲對齊每 40 毫秒的振幅嘴型。每段封包有錄音世代編號和位移，WebSocket 逐塊確認限制接收佇列大小。使用者開口插話、停止朗讀或斷線時，會清除待播波形與對應字幕。[Godot 音訊同步](https://docs.godotengine.org/en/stable/tutorials/audio/sync_with_audio.html)

## 驗收

一般模式可以在獨立的 PipeWire 音訊環境驗證打字、虛擬喇叭輸出、字幕和嘴型。測試同時檢查 Godot 從啟動到結束開啟的錄音串流數為零。選用 `stellar` 可測試預設角色插件，`custom` 可測試上方設定的模型與向量，`luna` 測試 Qwen 與 Luna 轉聲，`1` 測試系統聲線。

```bash
ANGELA_TEST_VOICE_OUTPUT=stellar GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_voice_devices.py::test_typed_reply_has_japanese_audio_caption_and_mouth_without_capture
```

用下列指令可重跑本機合成、辨識、中斷及嘴型同步測試。原生測試將「東京の天気を教えてください。」的合成音送入 Godot 麥克風使用的同一條音訊匯流排，在第一輪播放時再送入第二段語音，檢查辨識文字、舊播放停止與下一輪嘴型。測試使用虛擬音訊裝置，不需要收錄實體麥克風。

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_voice.py tests/integration/test_desktop_voice.py \
  tests/integration/test_stream_voice.py \
  tests/integration/test_godot_desktop.py::test_live_microphone_switch_and_echo
```

裝置測試在私有 PipeWire 上建立虛擬麥克風和喇叭，以回送通道將揚聲器聲音疊加到輸入。測試透過收合介面的麥克風開關啟動收音，輸入中文問句，在 Angela 朗讀期間再次發話，檢查純回音不會搶話、插話能本機切斷播放。第二輪播放時關閉開關，核對輸入裝置釋放及虛擬喇叭收到非靜音波形。

```bash
ANGELA_TEST_VOICE_DEVICES=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_voice_devices.py
```

早期曾以本機 Qwen3.5-9B 驗證雙語路由，使用 Whisper small、eSpeak NG 與 Open JTalk 分別測試中文與日文。現在桌寵的輸入可以是中文，對話文字、字幕及朗讀統一使用日語。

Luna 環境完成安裝後，可用下列命令驗證真實模型。測試會從桌寵的情緒事件和文字回覆開始，經兩階段推理後檢查非靜音的 40 kHz PCM、嘴型幀以及播放完成事件。這些測試可在麥克風關閉時執行。

```bash
ANGELA_TEST_LUNA=1 ANGELA_TEST_LUNA_VOICE=1 ANGELA_QWEN_DEVICE=cuda \
  GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_voice_preview.py tests/integration/test_qwen_voice.py \
  tests/integration/test_luna_rvc.py tests/integration/test_emotional_voice.py \
  tests/integration/test_voice.py tests/integration/test_desktop_voice.py \
  tests/integration/test_desktop_websocket.py
```

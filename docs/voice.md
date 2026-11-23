# 桌面語音對話

啟動 Angela 時，麥克風預設關閉。點一下角色下方的麥克風即可連續用中文說話。按鈕會顯示「聆聽」和音量變化。說完停頓約 0.85 秒後，Angela 會辨識語音、把文字加入同一個對話，再透過系統輸出裝置朗讀回覆。再點一次按鈕就會停止收音與當前播放。打開聊天時麥克風會移到標題列，收合聊天後會回到角色下方。

聊天面板保留日語的「日語錄音」與「連續」選項。「日語錄音」可逐次對話，再按一次可提早送出。「朗讀」可用於鍵盤輸入的對話。朗讀聲線由本機語音設定決定。

連續交談時，偵測到持續說話會打斷上一輪，並保留約半秒的句首音訊。使用外放喇叭時若 Angela 的回覆觸發插話，可改用耳機。麥克風連續四秒收到近乎全靜音的資料時，按鈕會顯示「無聲」。此時可在 KDE 音量面板查看預設輸入裝置和靜音狀態。每段錄音上限 30 秒，單輪朗讀最長 120 秒，完整回覆可在聊天記錄中閱讀。

## 女性情緒聲線與 Luna 基底

桌寵從當輪的 `avatar.behavior` 取得情緒與強度，以 Qwen CustomVoice 的 Ono Anna 女聲說出回覆，再用 LunaJP RVC v2 將同一段語音轉成 Luna 音色。RVC 使用附件內的模型及 FAISS 檢索索引，RMVPE 從 Qwen 輸出擷取音高。最終的 40 kHz 波形同時供播放及嘴型計算。中途關閉朗讀會取消當前語音工作。

本階段是 Luna 試聽基底。附件只有模型權重與索引，電影對白、演員參考錄音和後續校準集仍待取得。素材留在本機的 `local_assets/voice/`。[Qwen C 推理引擎](https://github.com/gabriele-mastrapasqua/qwen3-tts) · [官方 0.6B CustomVoice 權重](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice) · [RVC 安裝與模型驗證](luna-rvc.md)

### 對照試聽

從專案根目錄執行以下指令。它會保存兩個同源 WAV。第一個是 Luna 轉換結果，第二個是實際交給 Luna 的 Qwen 波形。換成 `--emotion neutral` 或 `sad` 並指定新檔名，可以對同一句話比較韻律。只想聽女聲基礎合成可選 `--voice qwen`，省略 `--source-output`。同一句話與種子便於比較；不同裝置或引擎版本仍可能有數值差異。

```bash
.venv/bin/python -m services.voice.preview '準備はできたよ。一緒に行こう。' \
  --language ja --emotion happy --intensity 0.75 --seed 42 \
  --output luna-happy.wav --source-output qwen-happy.wav
```

`--language` 可選 ja、zh、en。開心、悲傷、生氣和驚訝使用上游發佈的情緒向量；好奇與困惑借用驚訝，放鬆使用較慢的中性聲線。此 0.6B 配置的非零強度會選擇對應情緒，並按強度微調語速；零強度回到中性。可用 `--index-rate` 單獨比較檢索混合的影響。調整附件音色時，先用同一句 Qwen 波形比較音色、齒音、尾音、音高走勢與咬字，再決定是否更動基底。

若要在完全相同的輸入上比較兩個索引權重，可沿用上一步保存的 WAV，直接重跑轉換。

```bash
.venv/bin/python -m services.voice.preview --from-wav qwen-happy.wav \
  --index-rate 0.35 --output luna-happy-index035.wav
```

這份工作副本的試聽檔放在 `local_assets/voice/previews/`。日文同句的 Luna 中性、開心、悲傷輸出分別為 3.82、3.30、4.04 秒，中文開心版為 3.08 秒。共 9 份試聽（含 Qwen 原聲和索引對照）通過本機 Whisper 詞句核對，均無數位削波。各檔的雜湊、轉寫、基頻與音量記在同目錄的 `qa.json`。角色相似度與情緒表演仍需試聽判斷。

本機採 CUDA BF16 合成，CPU 路徑採 INT8。RTX 4070 Laptop 上曾測得實驗性 fused INT8 路徑輸出可播放的 WAV，但辨識不到指定台詞。以 BF16 合成四段新台詞，每段花 3.3～3.9 秒，Luna 轉換再需 5.7～6.1 秒。此版本會先完成整段推理再播放；同語言、同情緒的短句可合併，減少重複載入。

### 安裝與切換

工作副本使用引擎修訂 `ef339be58a778b062e1c14382347964552eae007` 與 Qwen 官方模型修訂 `85e237c12c027371202489a0ec509ded67b5e4b5`。另一台 Linux 主機可先安裝 C 編譯器、make 與 OpenBLAS 開發標頭，在專案根目錄按下列方式建立本機推理快取，再依 RVC 文件安裝轉換環境。上游預設下載腳本會取得當時的官方模型；重建本次測試請使用上列模型修訂。引擎的 `presets/emovoice` 需要和執行檔一起保留。

```bash
git clone https://github.com/gabriele-mastrapasqua/qwen3-tts .cache/voice/qwen3-tts
git -C .cache/voice/qwen3-tts checkout ef339be58a778b062e1c14382347964552eae007
make -C .cache/voice/qwen3-tts blas
(cd .cache/voice/qwen3-tts && bash download_model.sh --model small)
```

本機的 `local_assets/voice/profile.toml` 可設定兩個值。CUDA 需要以 CUDA 支援編譯的 Qwen 可執行檔，CPU 版本使用 `qwen_device = "cpu"`。環境變數 `ANGELA_TTS_BACKEND`、`ANGELA_QWEN_DEVICE` 分別覆蓋對應欄位。可選 `qwen-luna`、`qwen`、`system` 三條聲音路徑。指定 Qwen 或 Luna 後遇到缺檔、轉換失敗或逾時，桌寵會顯示對應階段的錯誤。新安裝未設定時沿用系統語音。

```toml
backend = "qwen-luna"
qwen_device = "cuda"
```

## 本機依賴

工作副本已備妥 whisper.cpp 的 small-q5_1 與 tiny-q5_1 多語模型、Open JTalk、NAIST 詞典、NIT ATR503 M001 聲線及 eSpeak NG。日語語音為通用合成聲線。新 Debian 或 Ubuntu 環境可安裝 `open-jtalk`、`open-jtalk-mecab-naist-jdic`、`hts-voice-nitech-jp-atr503-m001` 和 `espeak-ng`，並在 PATH 或虛擬環境的 bin 放入 `whisper-cli`。Whisper 優先使用應用目錄下的 `data/models/whisper/ggml-small-q5_1.bin`，缺少時使用同目錄的 `ggml-tiny-q5_1.bin`。可用 `ANGELA_WHISPER_MODEL` 指定多語 GGML 模型。`ANGELA_JTALK_DICTIONARY` 與 `ANGELA_JTALK_VOICE` 可指定已取得使用權的本機詞典和聲線。[Whisper 模型](https://huggingface.co/ggerganov/whisper.cpp) · [Open JTalk](https://open-jtalk.sourceforge.net/) · [授權與歸屬](../THIRD_PARTY_NOTICES)

## 音訊與同步

Godot 只在使用者啟用錄音後開啟系統輸入裝置。混音執行緒從麥克風收音，在靜音匯流排保留兩秒緩衝，讓桌寵降低待機幀率時也能持續取得波形。連續模式在本機計算音量與說話停頓，偵測到發話才開始向 Core 傳送。原始錄音經採樣為 16 kHz 單聲道 PCM，經現有已驗證的 loopback WebSocket 分塊傳送。語音服務使用私人暫存目錄執行本機辨識與合成，結束後清理錄音及中間檔。辨識好的文字交給一般聊天服務，適用同一套模型傳送和對話儲存設定。麥克風音訊和合成波形不會寫入記憶庫。

播放端以本機音訊裝置的播放位置、混音時差和輸出延遲對齊每 40 毫秒的振幅嘴型。每段封包有錄音世代編號和位移，WebSocket 逐塊確認限制接收佇列大小。開新錄音、停止朗讀或斷線時清除待播波形，舊資料不再套用到嘴型。[Godot 音訊同步](https://docs.godotengine.org/en/stable/tutorials/audio/sync_with_audio.html)

## 驗收

用下列指令可重跑本機合成、辨識、中斷及嘴型同步測試。原生測試將「東京の天気を教えてください。」的合成音送入 Godot 麥克風使用的同一條音訊匯流排，在第一輪播放時再送入第二段語音，檢查辨識文字、舊播放停止與下一輪嘴型。測試使用虛擬音訊裝置，不需要收錄實體麥克風。

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_voice.py tests/integration/test_desktop_voice.py
```

中文裝置測試在私有 PipeWire 上建立虛擬麥克風和喇叭。測試點擊收合聊天時的麥克風，先驗證靜音提示，再從虛擬輸入播放中文問句。連續兩輪對話後，測試會在第二輪朗讀時點按鍵，驗證音訊停播、錄音裝置釋放，並從虛擬喇叭的波形確認曾有聲音輸出。

```bash
ANGELA_TEST_VOICE_DEVICES=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_voice_devices.py
```

另以本機 Qwen3.5-9B 和獨立的測試身分接上正式 Chatbot。中文語音「你好，你叫什麼名字？」經 Whisper small 辨識後，Angela 以「我是安潔拉·巴爾扎克，你可以叫我安潔拉」作答，eSpeak NG 產生約 13.8 秒的普通話回覆與嘴型資料。同一角色也能以日語回答姓名問題，由 Open JTalk 朗讀。

Luna 環境完成安裝後，可用下列命令驗證真實模型。測試會從桌寵的情緒事件和文字回覆開始，經兩階段推理後檢查非靜音的 40 kHz PCM、嘴型幀以及播放完成事件。這些測試可在麥克風關閉時執行。

```bash
ANGELA_TEST_LUNA=1 ANGELA_TEST_LUNA_VOICE=1 ANGELA_QWEN_DEVICE=cuda \
  GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_voice_preview.py tests/integration/test_qwen_voice.py \
  tests/integration/test_luna_rvc.py tests/integration/test_emotional_voice.py \
  tests/integration/test_voice.py tests/integration/test_desktop_voice.py \
  tests/integration/test_desktop_websocket.py
```

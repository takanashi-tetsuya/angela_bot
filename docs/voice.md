# 桌面語音對話

啟動 Angela 時，麥克風預設關閉。點一下角色下方的麥克風即可連續用中文說話。按鈕會顯示「聆聽」和音量變化。說完停頓約 0.85 秒後，Angela 會辨識語音、把文字加入同一個對話，再透過系統輸出裝置朗讀回覆。再點一次按鈕就會停止收音與當前播放。打開聊天時麥克風會移到標題列，收合聊天後會回到角色下方。

聊天面板保留日語的「日語錄音」與「連續」選項。「日語錄音」可逐次對話，再按一次可提早送出。「朗讀」可用於鍵盤輸入的對話。日語使用 Open JTalk，中文與英文使用 eSpeak NG。

連續交談時，偵測到持續說話會打斷上一輪，並保留約半秒的句首音訊。使用外放喇叭時若 Angela 的回覆觸發插話，可改用耳機。麥克風連續四秒收到近乎全靜音的資料時，按鈕會顯示「無聲」。此時可在 KDE 音量面板查看預設輸入裝置和靜音狀態。每段錄音上限 30 秒，單輪朗讀最長 120 秒，完整回覆可在聊天記錄中閱讀。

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

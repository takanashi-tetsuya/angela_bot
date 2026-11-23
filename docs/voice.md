# 桌面日語語音

連線後可點「日語錄音」開始一輪交談。說完停頓約 0.85 秒即可送出，也可以再點一次送出。辨識結果會顯示在原來的對話記錄，由目前登入的桌面身分沿用同一份角色、心理與記憶上下文。普通文字輸入可單獨勾選「朗讀」。日語使用 Open JTalk，中文和英文使用 eSpeak NG。

戴上耳機後勾選「連續」，便能反覆交談。朗讀或思考期間，持續開口會停止上一輪，保留約半秒的句首音訊並開始新一輪。也可按錄音鍵立即打斷。「連續」使用本機音量判定，外放揚聲器的回授可能觸發插話。取消「連續」或關閉桌寵即可停止收音。每段錄音上限 30 秒，單輪朗讀最長 120 秒，較長的回覆可在文字記錄中閱讀。

## 本機依賴

工作副本已備妥 whisper.cpp 多語 tiny-q5_1、Open JTalk、NAIST 詞典、NIT ATR503 M001 聲線及 eSpeak NG。日語語音為通用合成聲線。新 Debian 或 Ubuntu 環境可安裝 `open-jtalk`、`open-jtalk-mecab-naist-jdic`、`hts-voice-nitech-jp-atr503-m001` 和 `espeak-ng`，並在 PATH 或虛擬環境的 bin 放入 `whisper-cli`。Whisper 預設模型路徑為應用目錄下的 `data/models/whisper/ggml-tiny-q5_1.bin`。設定 `ANGELA_WHISPER_MODEL` 可選擇較大的多語 GGML 模型；`ANGELA_JTALK_DICTIONARY` 與 `ANGELA_JTALK_VOICE` 可指定已取得使用權的本機詞典和聲線。[Whisper 模型](https://huggingface.co/ggerganov/whisper.cpp) · [Open JTalk](https://open-jtalk.sourceforge.net/) · [授權與歸屬](../THIRD_PARTY_NOTICES)

## 音訊與同步

Godot 只在使用者啟用錄音後建立靜音擷取匯流排。原始錄音經採樣為 16 kHz 單聲道 PCM，經現有已驗證的 loopback WebSocket 分塊傳送。語音服務使用私人暫存目錄執行本機辨識與合成，結束後清理錄音及中間檔。辨識好的文字交給一般聊天服務，適用同一套模型傳送和對話儲存設定。麥克風音訊和合成波形不會寫入記憶庫。

播放端以本機音訊裝置的播放位置、混音時差和輸出延遲對齊每 40 毫秒的振幅嘴型。每段封包有錄音世代編號和位移；WebSocket 逐塊確認限制接收佇列大小。開新錄音、停止朗讀或斷線時清除待播波形，舊資料不再套用到嘴型。[Godot 音訊同步](https://docs.godotengine.org/en/stable/tutorials/audio/sync_with_audio.html)

## 驗收

用下列指令可重跑本機合成、辨識、中斷及嘴型同步測試。原生測試將「東京の天気を教えてください。」的合成音送入 Godot 麥克風使用的同一條音訊匯流排，在第一輪播放時再送入第二段語音，檢查辨識文字、舊播放停止與下一輪嘴型。測試使用虛擬音訊裝置，不需要收錄實體麥克風。

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_voice.py tests/integration/test_desktop_voice.py
```

另以相同的 Godot 擷取與播放路徑連到真實 Chatbot，將日語姓名問題送入新建立的桌面身分。實測 whisper.cpp 辨識後，本機 Qwen3.5-9B 在電影角色設定下以「私はアンジェラ・バルザックです」回答，Open JTalk 生成約 16 秒音訊，從播放至結束均由該段波形控制嘴型。

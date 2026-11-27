# Luna 日語直接合成

此實驗將附件的 LunaJP RVC v2 用作教師。Qwen 先用 Ono Anna 日語聲線及 EmoVoice 生成台詞，Luna 轉聲得到帶情緒標籤的目標音訊。訓練時固定 Qwen3-TTS-12Hz-0.6B-CustomVoice 主幹，更新供原生推理引擎讀取的 1,024 維聲線向量。部署直接版只需 Qwen 和本機學得的向量。[推理引擎的情緒控制](https://github.com/gabriele-mastrapasqua/qwen3-tts#emotion--expressivity-on-the-small-06b--) · [Qwen 模型卡](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice)

## 訓練與使用

第一輪的 `local_assets/voice/luna-ja-training/speaker.bin` 從日語教師語料擬合 Luna 的基礎聲線。第二輪固定此聲線，分別擬合開心、悲傷、生氣和驚訝。每組從 Luna 基底加上對應的上游通用情緒方向開始。以整句切分訓練、驗證與測試集，同句不同情緒屬於同一組。訓練目標是預測教師音訊的 Qwen codec 符號。驗證集選擇權重，測試集另行評分。[聲線訓練](../scripts/train_japanese_speaker.py) · [情緒訓練](../scripts/train_japanese_emotions.py)

在已配置本機教師及訓練依賴的工作副本中執行。訓練環境沿用 CUDA PyTorch、官方 `qwen-tts` 與本地 0.6B 權重。範例將重跑結果寫到新的目錄。正式直接合成讀取 `local_assets/voice/luna-emotion-v1/`。

```bash
.venv/bin/python -m scripts.prepare_luna_corpus
env PYTHONPATH=.cache/voice/training-deps .cache/rvc/venv/bin/python -m scripts.train_japanese_emotions \
  --manifest local_assets/voice/corpus/emotion-ja-v1/manifest.jsonl \
  --model .cache/voice/qwen3-tts/qwen3-tts-0.6b \
  --directions .cache/voice/qwen3-tts/presets/emovoice \
  --speaker local_assets/voice/luna-ja-training/speaker.bin \
  --output local_assets/voice/luna-emotion-reproduction
```

在開麥功能關閉的情況下，亦可獨立試聽。請為每次試聽指定新的 WAV 路徑。

```bash
.venv/bin/python -m services.voice.preview '今日はここで、少し休みましょう。' \
  --voice direct --language ja --emotion happy --intensity 0.75 --seed 42 \
  --output local_assets/voice/direct-happy-preview.wav
```

桌寵後端名稱為 `qwen-luna-direct`。使用 `ANGELA_TTS_BACKEND=qwen-luna-direct` 啟動桌寵可為單次執行選用直接版。強度 0 使用中性聲線，強度 1 使用該情緒的完整向量。中間值在兩者間插值並維持向量長度，再沿用該情緒的語速設定。好奇與困惑沿用驚訝向量並調整速度，放鬆沿用中性，恐懼和厭惡仍用上游通用方向。影像、麥克風、聊天和記憶均沒有參與訓練。[合成實作](../services/voice/qwen.py) · [情緒向量](../services/voice/luna_emotion.py)

## 比較方法

以同一句保留台詞、相同情緒、強度與種子，依次測量逐句新開 RVC、預熱後重用 RVC，以及直接 Qwen 合成。每次 Qwen 均啟動新的原生程序。量測從呼叫合成直到音訊與嘴型資料可以交付，涵蓋桌寵依實際播放裁切過長首尾靜音的時間。聊天模型、麥克風辨識、WebSocket 與音效卡緩衝另計。RTF 為合成耗時除以可播放時長。[計時程式](../scripts/benchmark_luna_tts.py)

```bash
.venv/bin/python -m scripts.benchmark_luna_tts local_assets/voice/benchmarks/luna-repeat
ANGELA_TEST_VOICE_OUTPUT=direct .venv/bin/python -m pytest -s \
  tests/integration/test_voice_devices.py -k typed
```

評估聲線時，Praat 量測有聲幀的基頻中位數。SpeechBrain ECAPA-TDNN 在本機比較合成音訊與 Luna 教師的嵌入餘弦，另以不同句子的中性 Luna 樣本作參照。這些量測可用來發現聲線偏移。角色相似度與情緒表達仍以日語試聽判斷。[評估程式](../scripts/evaluate_luna_voice.py) · [評估模型卡](https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb)

本機評估使用 SpeechBrain 1.0.3 與模型版本 `0f99f2d0ebe89ac095bcc5903c4dd8f72b367286`。程式先比對官方權重的 SHA-256，再以 CPU 執行。

```bash
env PYTHONPATH=.cache/voice/speaker-qa/deps:.cache/voice/training-deps \
  .cache/rvc/venv/bin/python -m scripts.evaluate_luna_voice \
  local_assets/voice/benchmarks/luna-repeat \
  --weights .cache/voice/speaker-qa/embedding_model.ckpt \
  --references local_assets/voice/luna-ja-training/manifest.jsonl
```

## 本機結果

在 RTX 4070 Laptop 8 GiB 上，以「今日はここで、少し休みましょう。」測試中性、開心、悲傷，強度 0.75、種子 42。每種情緒測兩次，第二輪反轉後端順序。測試時桌面仍運行，顯存和系統負載並非固定。下表每列包含六次合成。

| 生成路徑 | 可播放時間中位數 | 範圍 | RTF 中位數 |
| --- | ---: | ---: | ---: |
| 直接 Qwen＋Luna 情緒向量 v1 | 5.64 秒 | 4.72～8.47 秒 | 2.01 |
| Qwen＋逐句啟動 Luna RVC | 21.47 秒 | 18.22～27.20 秒 | 7.07 |
| Qwen＋已預熱的 Luna RVC | 6.19 秒 | 5.64～8.56 秒 | 2.12 |

預熱另耗 9.91、11.94 秒。直接版比逐句啟動少等約 15.84 秒，比已預熱者少 0.55 秒。後兩者的量測範圍重疊。18 次輸出的本機日語 Whisper 轉寫均符合該句，未觀察到 PCM 削波。每次推理仍需先合成一個語段，這組成績沒有量測串流首音或聊天延遲。

另用正式 Godot 用戶端、固定回覆與私有 PipeWire 走完打字朗讀。RVC 模型沒有掛入該次試驗環境。虛擬喇叭收到 42,819 個超過測試門檻的 16 kHz PCM 樣本，字幕為「こんにちは。こちらはアンジェラ。よく聞こえています。」，嘴型 Blend Shape 峰值 0.566，Godot 沒有開啟錄音串流。

教師語料有 30 段，合計 110.36 秒。四種情緒向量使用 12 段訓練、4 段選擇 epoch、8 段保留評分。中性基底固定，其餘六段中性音供對照。訓練 96 步，耗時 39 秒。與原先通用情緒方向相比，保留音訊預測損失從 2.8740 降至 2.8676，但在八段保留音訊中，標記的情緒在四種條件裡得分最佳的次數從 4 降至 1。此指標測量音訊符號預測，無法取代實際試聽。

在同一測句上，直接版與 Luna 教師的有聲幀基頻中位數分別為中性 273/251 Hz、開心 296/224 Hz、悲傷 245/233 Hz。與不同句子的 Luna 中性教師向量相比，直接版的聲紋餘弦為 0.59、0.54、0.45；RVC 輸出為 0.87、0.84、0.88。這批數據顯示直接版仍有可量測的音色差距，尤其開心時的音高。完整計時、音訊、語料與訓練報告均保存在本機 `local_assets/voice/`。

另以相同日語資料訓練了一個加入情緒排序損失的候選，保存為 `luna-emotion-ranked`。在上述八段資料中，標記情緒得分最佳的次數提升至 2/8，通用方向為 4/8。在一個額外的獨立日語句子上比較開心和悲傷時，通用方向為 1/2，直接版 v1 和排名候選均為 2/2。這份交叉檢查的句子數仍太少，目前桌寵的直接合成選項與上表速度成績均使用 v1。

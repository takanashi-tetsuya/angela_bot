# 在本機重建 Luna 音色轉換

Luna 是此階段的音色基底。Qwen 負責文本、情緒與語調；RVC 以 Qwen WAV 的語音特徵與 RMVPE 基頻為輸入，用 Luna 模型和索引產生 40 kHz 單聲道 PCM16 WAV。下列安裝在 Linux、Python 3.12 與專案根目錄執行。桌寵 Python 和 RVC 各使用自己的虛擬環境。[RVC 上游 CLI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/blob/81eed5e8f68b6bed1789f682fe78cdd324495afc/docs/en/cli.md)

## 匯入附件

```bash
.venv/bin/python -m services.voice.rvc "/home/liu/Downloads/LunaJP_e450_s26550_RVCv2_RMVPE.zip"
```

匯入器核對兩個成員的大小與 SHA256，再把完整檔案組放入私人目錄 `local_assets/voice/luna/`。這份 ZIP 包含第 450 epoch 的 RVC v2、40 kHz、F0 權重，以及 768 維、55,565 筆特徵的 FAISS 索引。附件未附授權文件或訓練音訊，模型及轉換音檔留在本機。[匯入器與校驗值](../services/voice/rvc.py)

## 安裝離線推理環境

```bash
mkdir -p .cache/rvc
cd .cache/rvc
git clone https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI upstream
git -C upstream checkout --detach 81eed5e8f68b6bed1789f682fe78cdd324495afc
../../.venv/bin/python -m venv venv
venv/bin/python -m pip install 'torch==2.5.1' --index-url https://download.pytorch.org/whl/cu124
venv/bin/python -m pip install 'numpy==1.26.4' 'transformers==4.49.0' \
  'faiss-cpu==1.13.0' 'librosa==0.10.2.post1' 'av==15.1.0' \
  'ffmpeg-python==0.2.0' 'praat-parselmouth==0.4.7' 'soundfile==0.14.0'
```

上述 Torch 版本對應此機器的 NVIDIA CUDA 12.4 runtime。CPU 部署可選 PyTorch 官方 CPU wheel。音訊解碼需要 `ffmpeg` 與 `ffprobe` 在 PATH。上游會自行選擇 CPU 或 CUDA。可用 `ANGELA_RVC_PYTHON`、`ANGELA_RVC_ROOT` 分別指定其他 RVC Python 執行檔和相同版本的 checkout。

首次安裝需下載公開的 RMVPE 與 HuBERT/ContentVec。請在剛才的 `.cache/rvc` 目錄執行，保留模型檔與設定檔的相對位置。[上游模型清單](https://huggingface.co/lj1995/VoiceConversionWebUI/tree/main/hubert_base)

```bash
model_url='https://huggingface.co/lj1995/VoiceConversionWebUI/resolve/main'
mkdir -p upstream/assets/{hubert_base,rmvpe}
for file in config.json preprocessor_config.json pytorch_model.bin; do
    curl -fL --retry 3 -C - "$model_url/hubert_base/$file" -o "upstream/assets/hubert_base/$file" || exit 1
done
curl -fL --retry 3 -C - "$model_url/rmvpe.pt" -o upstream/assets/rmvpe/rmvpe.pt
sha256sum -c <<'SUMS'
0346950779dfb7f9316fa74ed846e2b8a22a08eedfdc5387b73f327cb1a4a7cf  upstream/assets/hubert_base/config.json
7c1976a680fb7acc757cd36fb08eef878fa36c70b4c9d2d595df9c608bbbbf0e  upstream/assets/hubert_base/preprocessor_config.json
cc8c20f4b90a520757260197a3ff2505705a7adbd20ad9eeaa4e1a9b38442ef5  upstream/assets/hubert_base/pytorch_model.bin
6d62215f4306e3ca278246188607209f09af3dc77ed4232efdd069798c4ec193  upstream/assets/rmvpe/rmvpe.pt
SUMS
```

## 音色校準

預設保留原音高（0 半音），使用 speaker 0、RMVPE、索引權重 0.65、音量包絡混合 0.30、清音保護 0.33。可用 `convert(source_wav, index_rate=0.35)` 與 `convert(source_wav, index_rate=0.65)` 比較同一段 Qwen 輸入。索引權重可設 0～1。RVC 隨機種子預設為 42，可透過 `seed` 指定；此種子與 Qwen 的文字生成種子分開。轉換程式在本機推理，強制 Torch 使用僅載入權重模式，停用 CUDA Graph 以節省短句所需的顯存。缺檔或輸出格式異常會回報失敗。[語音試聽與桌寵播放](voice.md)

### 本機索引對照

使用上游隨附的日文 `samples/japanese_ono_anna.wav`，保持來源、音高設定及 RVC 種子 42 一致，只改檢索權重。下表是該句的實測；F0 統計只使用有聲幀。

| 版本 | 時長 | 基頻中位數 | 峰值 |
| --- | ---: | ---: | ---: |
| Qwen 預設聲線 | 10.480 秒 | 294.0 Hz | −14.49 dBFS |
| Luna，索引 0.35 | 10.460 秒 | 294.3 Hz | −11.25 dBFS |
| Luna，索引 0.65 | 10.460 秒 | 294.5 Hz | −11.19 dBFS |

三份檔案均無 PCM 削波，Whisper small-q5_1 在指定日語、無提示詞的條件下對三者給出相同轉寫。因此保留 0.65 作為目前預設。兩個權重都保留了本句的音高及咬字，待電影參考到手後，再比較角色音色與表演相似度。

可在專案根目錄執行以下回歸。在同一個 eSpeak 開發測試片段上，兩次轉換共用種子，只切換 RVC 索引權重，檢查兩份 WAV 具有相同時長、有效振幅與可量測的差異。完整 Qwen 試聽另使用正式文字合成入口。

```bash
ANGELA_TEST_LUNA=1 .venv/bin/python -m pytest tests/integration/test_luna_rvc.py
```

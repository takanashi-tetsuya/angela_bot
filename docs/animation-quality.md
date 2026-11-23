# 自然動作品質驗收

以本機私人 Angela VRM 的 157 骨骼角色運行 Godot 4.7.2（`ed1daf0bf`）。基線為 Git `69bce93`。另用修正版跑兩次，保留相同素材與 IK，只切換慣性轉場。三組都使用正式 Avatar、AnimationTree、實際模型與同一個最終骨架觀測器。修正版的生產動畫程式與素材指紋為 `75a1de58b5615a77`。[Playground 操作](animation-playground.md) · [現況審查](animation-audit.md)

## 可重現測試

| 序列 | 輸入 | 人工觀察 |
| --- | --- | --- |
| A | 固定模擬游標右上方向，0.50 s 注視、1.20 s 指向、2.80 s 回正 | 由眼睛移至頭、肩、手的先後是否自然，指尖是否對準注視方向。 |
| B | 說話，由中性轉為生氣、驚訝，再回到中性與待機 | 表情強弱和手勢是否符合台詞，恢復平靜時肩膀是否僵硬。 |
| C | 揮手，分別在 0.20、0.55、1.10 s 接管為抱胸 | 用正面及側面觀察動作方向、腕部前後關係及肩甲穿模。 |
| D | 0.00、0.55、1.20、1.90、2.50 s 依序揮手、抱胸、攤手、指向、聳肩 | 手勢間是否重複垂手，能否辨認每個動作的重點。 |
| E | 65 s，35 s 開始短句，38 s 回到待機 | 檢查呼吸、視線、衣髮及手指的頻率，角色能否長時間安靜。 |

每個案例從全新場景開始。程序動作種子 7129、眨眼種子 911，固定中心注視，預熱 0.5 秒。B/E 的台詞與 40 ms 合成能量序列送入正式播放時鐘和表演入口，讓輸入可重播。此項量測覆蓋動畫同步，不包含 TTS 推理、語音裝置延遲與逐詞對齊。GUI 的實際幀率取決於繪製及顯示器，基準使用 Godot `--fixed-fps`。

## 骨骼數據

表格數值是全段中相鄰兩幀最大的單骨局部旋轉角（度）。每格依序列出 **原版／新 Crossfade／新慣性轉場**。比較剪輯素材、接管仲裁及 IK 的整體改動時使用首尾兩項，專門比較轉場方法時使用後兩項。度／幀應在同一 FPS 欄內比較。

| 序列 | 30 FPS | 60 FPS | 144 FPS |
| --- | --- | --- | --- |
| A 注視與指向 | 9.55 / 18.25 / 14.89 | 5.63 / 9.00 / 7.26 | 2.75 / 3.73 / 2.95 |
| B 對話情緒 | 15.47 / 10.98 / 12.82 | 7.73 / 5.50 / 6.58 | 3.18 / 2.29 / 2.75 |
| C 在 0.20 s 抱胸 | 14.75 / 14.75 / 13.92 | 7.39 / 7.40 / 7.04 | 3.15 / 3.20 / 2.94 |
| C 在 0.55 s 抱胸 | 14.75 / 17.90 / 14.58 | 7.39 / 8.95 / 7.76 | 3.15 / 3.74 / 3.25 |
| C 在 1.10 s 抱胸 | 14.75 / 20.61 / 13.92 | 7.39 / 10.55 / 7.04 | 3.15 / 4.43 / 2.94 |
| D 連續五個手勢 | 14.75 / 17.90 / 15.46 | 7.39 / 8.95 / 7.90 | 3.15 / 3.74 / 3.30 |
| E 長待機與短對話 | 15.56 / 10.29 / 12.05 | 7.77 / 5.22 / 6.13 | 3.20 / 2.19 / 2.54 |

- **A 與 B**。A 新增手臂及食指朝向目標的表演，手臂幅度會改變全段最大角度。B 在 60 FPS 實際啟用的語意手勢包含 `hand_on_hip` 與 `shrug`。原版的說話狀態切換在 B/E 測得腳掌水平漂移 19.82、19.82 cm。修正後所有案例與幀率的最大水平漂移 0.00002 cm，限於本模型的靜止地面。
- **C 的可中斷性**。原版在三個切換點都拒絕抱胸。60 FPS、0.55 s 的命令下，新 Crossfade 在 0.800 s 首次讓目的剪輯的上身層權重達到 10%，慣性轉場在 0.567 s 達到同一門檻。慣性偏移在接管後繼續衰減。此門檻量的是實際剪輯參與混合的時間，視覺上何時能認出抱胸還需觀看。
- **抱胸姿態**。修正原素材前，抱胸保持期的兩腕橫向間距平均 +2.72 個肩寬，兩腕中點位於骨盆到胸椎高度的 36%。修正後，同一 C 序列與幀率量得 -0.24 個肩寬、高度 111%。間距投影到當幀左右上臂根部的連線，負值表示左右腕已交叉。服裝表面與手指接觸仍須從側面觀看。
- **D 的連續性**。原版接受五次請求中的兩個。修正版五個上身剪輯都曾超過 10% 實際權重。60 FPS 的全段最大角加速度為 17,284 / 36,325 / 19,772 °/s²。各組執行了不同數量的動作，原版較小的峰值也可能來自拒絕接管。
- **E 與幀率**。E 在 60 FPS 的峰值角加速度為 26,144 / 18,756 / 5,880 °/s²。高幀率會顯露原始剪輯關鍵幀與眼球快速轉移的速度轉折。144 FPS 的 C（0.55 s）峰值為 46,025 / 86,241 / 31,898 °/s²。JSON 會保留越過門檻的時間、峰值骨骼和時刻，便於在 Playground 重播。

144 FPS 的 D 仍有右上臂的瞬時角加速度提示，C 也有前臂取樣超過門檻。這些數值受剪輯原有關鍵幀切線與快速連續換向影響。測得雙腕交叉和足部穩定，仍需人工決定揮手的弧線、抱胸的戒備感、聳肩強度與食指表演是否符合 Angela。

## 處理器成本

在 AMD Ryzen 7 8845H、headless、觀測器關閉時，對相同七段序列獨立執行三次，報告整個 Godot 程序 user + system CPU 時間的中位數除以模擬幀數。每輪有 30 FPS 的 2,682 幀、60 FPS 的 5,364 幀或 144 FPS 的 12,873 幀。包含程序啟停、模型載入、預熱和引擎工作，不含 GPU 繪製及資源匯入。這些數字無法直接換算螢幕上的 FPS。

| 固定 FPS | 原版 ms/幀 | 修正版 ms/幀 | 差值 ms/幀 |
| --- | --- | --- | --- |
| 30 | 0.782 | 0.853 | +0.070 |
| 60 | 0.435 | 0.545 | +0.110 |
| 144 | 0.247 | 0.322 | +0.075 |

## 量測方式與限制

- `Skeleton3D.skeleton_updated` 發出時讀取實際蒙皮姿態，保留該更新幀最後一次通知，避免零時間重算被誤列為一幀。對存在的 21 個主要角色骨記錄相對 rest 的旋轉向量，以最短弧四元數差除以 dt 得速度，再由速度向量差和相鄰步長求角加速度。
- 旗標可引導排查。單幀旋轉 16°、角速度 850°/s、角加速度 22,000°/s² 是此工具的檢查門檻。關節活動範圍使用眼、頭、頸、肩、肘、膝的保守 rest 角；足部在已知靜止站姿以首幀的水平位置作量測原點；腕或肘端點進入內軀幹膠囊時提示。腳掌轉動、腳趾、甲片、衣物網格自交與視覺吸引力不在這些代理幾何量測內。
- 衝突檢查會對照啟用的上身和頭部 OneShot 的真實軌道、Godot 骨骼過濾器及混合權重。基礎層與程序修正在已指定的順序疊加。外加 GDExtension 或第三方 modifier 對骨骼的私有寫入不會被此檢查攔截。
- 當次報告保存在本機 `local_assets/previews/quality-before.json`、`quality-crossfade.json`、`quality-after.json`、`quality-before-cpu.json` 與 `quality-after-cpu.json`。私人模型與檔案路徑不打包。重現整份測試可用以下指令，省略 `--avatar` 即會使用公開 GLB。

```bash
mkdir -p local_assets/previews
.venv/bin/python scripts/benchmark_motion.py --revision 69bce93 --mode crossfade --avatar local_assets/Angela-Balzac.vrm --output local_assets/previews/quality-before.json
.venv/bin/python scripts/benchmark_motion.py --mode crossfade --avatar local_assets/Angela-Balzac.vrm --output local_assets/previews/quality-crossfade.json
.venv/bin/python scripts/benchmark_motion.py --avatar local_assets/Angela-Balzac.vrm --output local_assets/previews/quality-after.json
.venv/bin/python scripts/benchmark_motion.py --avatar local_assets/Angela-Balzac.vrm --timing-only --repeats 3 --output local_assets/previews/quality-after-cpu.json
.venv/bin/python scripts/benchmark_motion.py --revision 69bce93 --mode crossfade --avatar local_assets/Angela-Balzac.vrm --timing-only --repeats 3 --output local_assets/previews/quality-before-cpu.json
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_animation_playground.py tests/integration/test_motion_quality.py
```

要定位單一骨骼，可加 `--fps 60 --cases C --trace-bone rightLowerArm`。額外輸出的逐幀欄包含幀號、時間、相對 rest 的角度、角速度、上身剪輯、混合權重與慣性過渡剩餘時間。測試另向公開骨架注入已知的 110° 跳變、肘部進入軀幹與重複遮罩，確認相應診斷能標記這些故障。[觀測器](../apps/desktop/playground/quality/PoseDiagnostics.gd) · [序列](../apps/desktop/playground/quality/QualitySequence.gd) · [基準命令](../scripts/benchmark_motion.py)

含私人 VRM 重播的品質與 Playground 測試共 7 項通過，另在公開 GLB 跑相同三檔重播、故障注入與重建場景共 5 項通過。包含 UI 實際開關、資料匯出，以及每段動作曾達到觀測權重的斷言。

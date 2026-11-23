# 為 Angela 製作可銜接的動作

動作庫以 VRM humanoid role 描述身體部位。先用短片段說清楚動作意圖和接觸，再決定準備、發力、停留與退出的時間。在角色揮手的中段切進新手勢，也是製作時應預覽的使用情境。

## 資源與座標

- 在打包的 `assets/animations` 或外部目錄放置 `*.motion.json`。外部目錄以 `ANGELA_MOTION_LIBRARY_DIR` 傳給啟動器。先用 `--playground` 載入公開測試角色，再換目標 VRM 檢查。
- 保留原始授權、來源、作者、版本和再分發條款。確認允許預期的商業用途、衍生和分發才將動作提交到共用庫。私人角色模型留在 `local_assets`。新素材需在 `THIRD_PARTY_NOTICES` 留下可追溯資料。
- 確認來源角色的 bind pose、局部軸、左右方向、直立方向、長度單位和 root motion。既有 Quaternius 素材可參照 `scripts/convert_quaternius.py` 的轉換與驗證。每個角色的 Bone Rest 可以不同；執行時綁定會把解剖座標的旋轉轉回該角色的局部骨軸。
- 手作 `anatomical_euler` 軌使用角度，左右上臂有現有作者定義的放鬆臂參考角。轉換器產出的 `anatomical_quaternion` 使用單位四元數 `[x,y,z,w]`。旋轉鍵的首欄是片段內秒數。骨盆垂直位移 `hips_height` 以該角色髖至頭的 rest 高度為比例。帶平移的步行、轉身仍需要相應的位移與接觸製作。
- 使用實際 role 和盡量小的遮罩。upper 和 head 使用各自允許的 role；base 會建立完整姿勢。缺少選配關節的角色只會播放可用部位，全無可用軌道的選配手勢會略過。成對接觸的手勢應在實際目標模型上檢查肩寬、手長和服裝厚度。

## 片段描述

下例用一段輕微的前臂動作示範合法格式。它可以放到外部目錄測試。細小的旋轉容易觀察手臂和其他層是否互相干擾。

```json
{
  "version": 1,
  "motions": [{
    "id": "small_explanation",
    "layer": "upper",
    "duration": 1.4,
    "fade": 0.18,
    "priority": 26,
    "cooldown": 4,
    "semantics": ["explanation", "beat"],
    "emotions": ["curious"],
    "states": ["idle", "speak"],
    "mask": ["rightLowerArm"],
    "phases": [0.18, 0.40, 0.67],
    "minimum_hold": 0.20,
    "interrupt_windows": [[0.0, 0.25], [0.55, 1.0]],
    "excludes": [],
    "tracks": {
      "rightLowerArm": [[0.0, -12, 0, 0], [0.56, -39, 9, 0], [0.94, -38, 7, 0], [1.4, -15, 0, 0]]
    }
  }]
}
```

| 欄位 | 製作含義 |
| --- | --- |
| `semantics`、`emotions` | 由事件意圖尋找候選，情緒一致時加分。語音使用 point、question、negation、explanation、surprise、emphasis 和 beat。 |
| `states`、`excludes` | 可接受的 base ID，以及禁止與其他層同播的 clip ID。 |
| `phases` | 三個遞增的正規化時間，分別標記準備結束、主要動作達峰、保持結束。例子的重點在 0.56 秒。請逐格觀看片段後標記。 |
| `minimum_hold`、`interrupt_windows` | 語意選擇器的最低保留秒數和允許一般交接的正規化區間。高階語意可接管節奏手勢。人工導演的立即換鏡可繞過等待。 |
| `contacts`、`contact_windows` | 整段需要保持的接觸及分段接觸。例如 `"contact_windows":{"leftFoot":[[0.1,0.55]]}`。抬腳或移步前結束該段接觸。 |
| `requires_contacts` | 開始前必須已存在的接觸，例如 `["leftFoot"]`。有效角色為 leftFoot、rightFoot、leftHand、rightHand。腳部支撐已接到 IK。與物件固定接觸的手還需要具體目標和相應控制器。 |
| `loop_seam` | 已確認應該閉合的小偏差可指定末段修正秒數。上限為片長四分之一及 0.5 秒。執行時只調整不超過 2.5° 的旋轉端差與 0.0025 模型單位的位移端差。較大斷點應回到素材修正。 |

現有素材的補充表在 `assets/animations/performance.json`。擴充包可以在片段內直接填寫欄位。進場和出場特徵由最終綁定到目標角色的 clip 計算。手勢只取準備開始、中點及結束三個進場樣本，結合當前姿勢和關節速度選擇銜接點。這保留主要動作，適合目前的小型素材庫。

## 動作品質檢查

1. 在 Playground 比較同一切換時間與基礎姿勢的 Crossfade 和 Inertialization。依序測試準備、發力、保持和即將結束時被另一個手勢中斷。再於一次交接尚未結束時發出第三個指令。
2. 對照前臂以外的肩膀、胸腔和足底。分別關閉協調、IK、微動與次級動作，確認異常來自哪一道處理。檢查左右、背面及桌寵縮放後的輪廓，特別留意手穿過胸甲和手肘翻面。
3. 以同一台詞、音訊及時間記錄比較語音重點和手勢發力點。音量峰值是估計值。需要逐字準確時，提供經過核對的標記。
4. 在 30、60、144 FPS 重播並匯出結果，注意每幀位移應隨取樣率改變，角速度、足部漂移和完成時長才適合作跨幀率比較。用兩個不同 Bone Rest 的角色重跑 `tests/integration/test_natural_transition.py`。關節包絡、遮罩和接觸正確後，仍須人眼評估表演力度、節奏和角色風格。

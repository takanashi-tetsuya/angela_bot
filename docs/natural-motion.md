# Angela 的自然動作管線

基準版本 `69bce93` 使用同一個 Godot 4.7.2 場景、角色與動作庫。原系統已能混合頭部與上身、驅動表情和頭髮。這次把同層交接改成從已顯示姿態出發，再在角色實際說話時刻選擇手勢。原始盤點包含兩個模型的骨架、素材授權和 Bone Rest 差異。[修改前審查](animation-audit.md)

## 研究取捨

| 來源 | 在此專案採取的做法 |
| --- | --- |
| Bollo，GDC 2018 | 同一關節保留上一個輸出，切到新的輸入時求出旋轉差與速度差，使偏移在有限時間歸零。大動作依差距延長收斂，各骨可同時完成不同的交接。保留原 OneShot 與 crossfade 開關供比較。[原簡報](https://cdn.gearsofwar.com/thecoalition/publications/GDC%202018%20-%20Inertialization%20-%20High%20Performance%20Animation%20Transitions%20in%20Gears%20of%20War.pdf) |
| Kim 等，SIGGRAPH Asia 2024 | 借鑑以語言意圖、當前姿態及語音線索共同決定共語手勢。此庫只有少數語意相近的候選，採用可檢查的標記和姿態距離。每句台詞可以安靜說完。[論文](https://doi.org/10.1145/3680528.3687648) |
| BEAT，MIT | 將語句的意圖、表演的重點和執行時間分開。文字規則涵蓋疑問、否定、指向、解說、驚訝與強調；一個動作的準備時間由當前選中的片段決定。[BEAT 專案](https://www.media.mit.edu/projects/beat-the-behavior-expression-animation-toolkit/overview/) |
| Holden 等，SIGGRAPH 2020 | 採用可比較的姿態與速度特徵。這裡的查詢只掃描手勢準備階段的少量候選，權重直接用於目標角色身上。尚無足夠的起步、急停、轉向、根位移素材來訓練或驗證完整的移動模型。[作者出版頁](https://theorangeduck.com/page/publications) · [Learned Motion Matching](https://static-wordpress.ubisoft.com/montreal.ubisoft.com/wp-content/uploads/2020/07/09154101/Learned_Motion_Matching.pdf) |
| Starke 等，SIGGRAPH Asia 2019 | 借鑑動作目標與接觸狀態共同限制姿態，採用角色比例與明確的接觸區間。AI4Animation 指定專案供研究／教育、動捕資料屬 CC BY-NC；程式、權重及資料均未納入配送。[論文](https://doi.org/10.1145/3355089.3356505) · [作者的版權條款](https://github.com/sebastianstarke/AI4Animation#copyright-information) |
| 兩個 Godot motion matching 實作 | GuilhermeGSousa 展示了 AnimationTree 整合和帶根位移的姿態庫。ItsAshn 展示了 GDScript 的姿態與軌跡搜尋、接觸和診斷。兩個程式庫均標示 MIT。本次實作沿用專案現有資料格式，無須將二者的外掛、展示或資料集加入安裝包。[GuilhermeGSousa](https://github.com/GuilhermeGSousa/godot-motion-matching) · [ItsAshn](https://github.com/ItsAshn/godot-motion-matching) |
| Godot 官方文件 | 利用 AnimationTree 的狀態機、權重和過濾器；Godot 的骨骼修改器在 mixer 後處理姿態，按兄弟節點順序運行。對於手腳這類兩段鏈，專案內的解析解算方便保留原始扭轉、按角色比例限角並報告殘差。[AnimationTree](https://docs.godotengine.org/en/stable/tutorials/animation/animation_tree.html) · [SkeletonModifier3D](https://docs.godotengine.org/en/stable/classes/class_skeletonmodifier3d.html) · [Godot 的 IK 設計](https://godotengine.org/article/inverse-kinematics-returns-to-godot-4-6/) |

## 每幀的控制權

1. **提出意圖。** Core 使用既有情緒、活動和注意力事件。手動指定剪輯可以立即導向新姿態。一般自動選擇會檢查優先級、最低保留時間、可中斷窗口、前置接觸、互斥及冷卻。高階語意可提前接管單純的節奏手勢。
2. **尋找進場姿態。** 綁定到實際 rig 後，根據手勢遮罩內各關節的局部四元數、角速度與候選進場特徵評分，加入情緒與近期重複成本。基礎動作仍由行為、移動或手動命令決定。清楚指定的動作 ID 保有導演控制權。[PoseSelector](../apps/desktop/scripts/motion/PoseSelector.gd) · [MotionMetadata](../apps/desktop/scripts/motion/MotionMetadata.gd)
3. **合成剪輯並保留動量。** AnimationController 以同一時鐘推進 base 狀態機、upper、head，再處理慣性偏移。換遮罩前先處理舊 OneShot 請求，避免舊計時器在稍後幀重設手臂。慣性偏移使用四元數最短弧的旋轉向量與有界切線；五次曲線使偏移及其一、二階導數在結束時歸零。重定向擷取的是當時已修正的姿態。這個限制作用於轉場修正，藝術家原始 key 和後續 IK 可能有更高的角速度。[AnimationController](../apps/desktop/scripts/AnimationController.gd) · [PoseTransition](../apps/desktop/scripts/motion/PoseTransition.gd) · [GestureLayer](../apps/desktop/scripts/motion/GestureLayer.gd)
4. **處理全身與接觸。** LocalPose 在 Godot 的 modifier 回呼內依序加上呼吸、移重心、目標導向的胸肩與對側補償、視線與手指放鬆。手部主任務保有遮罩權重；眼、頸、頭各有不同反應速度和限幅。手腳 IK 消費同幀的合成結果，足部在支撐時保留位置及方向、在放腳時解除。目標過遠時限制工作範圍，缺少的骨鏈可直接跳過。現階段接觸面是角色局部座標中的平面。[LocalPose](../apps/desktop/scripts/LocalPose.gd) · [FullBodyCoordinator](../apps/desktop/scripts/motion/FullBodyCoordinator.gd) · [ContactIK](../apps/desktop/scripts/motion/ContactIK.gd)
5. **次級運動與表情。** VRM 已宣告且可支援的連續骨鏈由最後面的原生 spring simulator 擁有，未納入骨鏈的已知配件可接受阻尼修正。表情、眨眼及最終 PCM 的嘴型由既有形變混合器另行處理。診斷器在骨架更新訊號內觀察，因為修改器回呼後 Godot 會還原上游姿態。[ProceduralMotion](../apps/desktop/scripts/ProceduralMotion.gd) · [SecondaryMotion](../apps/desktop/scripts/SecondaryMotion.gd)

## 語音如何帶動手勢

Godot 在 WebSocket 握手宣告 `speech.performance`。後端將同一次合成的文字、情緒和強度附在該段 `voice.playback.begin`，和 PCM 及每 40 ms 一筆的能量包絡排進同一佇列。未宣告能力的客戶端收取原有封包。已知的意圖、指定手勢、正規化注視目標、帶時間的意圖標記都是選配。協定驗證範圍和型別。較早的伺服器仍可提供純嘴型播放。[語音協定](../packages/protocol/voice.schema.json) · [傳輸相容處理](../services/core/desktop_transport.py) · [分段資料來源](../services/core/desktop_voice.py)

目前 Qwen/Luna 沒有逐詞對齊資料。Godot 以標點劃分語句、粗估其時間區間，再以有聲能量和上升沿選一個重點，標記為 `estimated`。明確提供的時間標記使用 `provided`。相近的線索保留較具語意的一個，低表達強度的短句可以完全沒有手勢。開始播放後以音效裝置的實際播放位置校正延遲，提前一個動作的準備期送入剪輯。來不及完成準備時會記下實際時間。打斷朗讀會清掉待播線索並收回該段發起的手勢。[SpeechPerformance](../apps/desktop/scripts/motion/SpeechPerformance.gd) · [VoicePlayback](../apps/desktop/scripts/VoicePlayback.gd)

## 加素材與複驗

A～E 在 30、60、144 FPS 的逐項數據、處理器成本、觀測門檻和人工檢查步驟記錄於[自然動作品質驗收](animation-quality.md)。本機的 `local_assets/previews/motion-interruption-comparison.mp4` 並排呈現相同視角與指令下，原版和修正版對揮手中途改為抱胸的反應。A 的 `point-front.png` 與 `point-side.png` 保存在同一目錄；側面可見食指伸展，正面鏡頭下右前臂會遮擋部分臉部。這是角色構圖尚可微調的地方。

先檢查來源授權，再標記動作重點、骨骼遮罩和接觸。將新素材與庫中姿勢差距最大的一段互相銜接，檢查正面、側面及三個幀率的數據。真正的踏步、轉身、坐下／起身、精細握持、掌心朝向及衣甲接觸，需要有這些資訊的片段、角色約束或修正形變。地面代理與軀幹近似碰撞無法驗收單根髮絲、手指和盔甲的網格交叉。[製作規範](motion-authoring.md) · [Playground 操作](animation-playground.md)

## 修改檔案導覽

| 路徑 | 責任 |
| --- | --- |
| `assets/animations/performance.json`、`gestures.motion.json` | 為既有片段增加接觸、語意和動作階段；校正原抱胸片段的上臂及前臂關鍵幀。 |
| `apps/desktop/scripts/motion/{MotionMetadata,MotionLibrary,PoseSelector}.gd` | 驗證描述，在角色綁定時建立姿態特徵，選擇可行的片段及進場位置。 |
| `AnimationController.gd`、`motion/{GestureLayer,MotionComposer,PoseTransition}.gd` | 控制 native tree 時鐘、遮罩、優先級、轉場歷史、同層中斷及恢復。 |
| `AvatarModel.gd`、`LocalPose.gd`、`ProceduralMotion.gd`、`motion/{FullBodyCoordinator,ContactIK,PointingHand}.gd` | 綁定可用指骨，分配視線和軀幹偏移，解算接觸、手腕與食指朝向，最後套用次級運動。 |
| `AvatarController.gd`、`AvatarFrameRate.gd`、`DesktopWindow.gd`、`MotionDebugPanel.gd` | 接收語意及回覆事件，保留隱藏前的動作相位，於 F3 提供實際候選分數。 |
| `motion/SpeechPerformance.gd`、`EventClient.gd`、`VoiceControls.gd`、`VoicePlayback.gd` | 協商可選功能、從語句選擇動作並跟隨音訊裝置時鐘；保留說話動作的所有權，處理中途打斷。 |
| `services/core/{desktop_voice,desktop_transport}.py`、`packages/protocol/voice.schema.json` | 每段語音傳遞文字和情緒，可選時間標記及目標；相容既有客戶端。 |
| `apps/desktop/playground/AnimationPlayground.gd`、`panels/QualityPanel.gd`、`quality/{BoneOverlay,PoseDiagnostics,QualitySequence}.gd` | 重建同一正式 Avatar、重播、即時觀察、開關比較、記錄並匯出。 |
| `scripts/benchmark_motion.py`、`tests/integration` 下的 transition、body、co_speech、quality 及既有 Godot probes | 從指定 Git 版本重現基準，測試素材、整段姿態、動畫接管、音訊時序、已知故障與原有桌面功能。 |
| `MANIFEST.in`、`docs/`、`README.md` | 將新資料格式納入原始碼套件，記錄研究、製作規格、基準數據及啟動方式。 |

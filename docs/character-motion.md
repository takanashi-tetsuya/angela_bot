# Angela 的角色動作

在桌寵視窗有焦點時按 **F3** 可開啟動作檢視。先選 `walk` 並播放，再分別選 `palm_up` 與 `tilt`。角色會保持步態，在同一段時間攤手和歪頭。面板顯示各層的剪輯、混合權重、剩餘冷卻、情緒、注意力與程序偏移。可切換滑鼠、固定視線目標或回正。按 × 或 Esc 結束預覽。獨立預覽也可以用 `.venv/bin/angela-desktop --standalone --action seated` 啟動。

## 實際資產與綁定

| 來源 | 實際內容 | 使用方式 |
| --- | --- | --- |
| 公開佔位 GLB | 17 個蒙皮關節、7 個表情目標，沒有動畫剪輯 | 以語意骨名綁定，缺少的眼骨、手掌或腳掌軌會跳過 |
| 工作副本的 Angela VRM 1.0 | 157 個蒙皮關節、51 個 humanoid 映射、13 個預設表情、8 條 spring chain，沒有動畫剪輯 | 以 VRM humanoid 映射、表情綁定與彈簧鏈驅動 |
| Quaternius Universal Animation Library [Standard] | 附件的原地版 GLB 有 43 段剪輯，包含一段 T-pose | 採用 6 段。角色模型與原始下載檔分開存放。[作者與 CC0 授權](https://quaternius.com/packs/universalanimationlibrary.html) |

從附件匯入的基礎動作是 `idle`、`walk`、`formal_walk` 和 `seated`。上半身的 `explain` 與 `reach_forward` 取自交談和互動剪輯。其餘為項目內已有或新增的簡化姿態。兩個驗收模型的目錄均含 11 個基礎動作、9 個上身手勢和 3 個頭部手勢。坐姿可在沒有椅子的場景預覽。

可以用以下指令重建同一份動作資料。轉換工具以 15 Hz 取樣原剪輯的四元數，將未對應的中段脊椎旋轉併入下一個語意關節。髖部保留垂直位移，以模型靜止時的髖到頭距離換算高度。執行時 Godot 在取樣點間插值。這條路徑支援兩個驗收模型採用的 Y 向上、面向 +Z 的人形 T-pose。[轉換工具](../scripts/convert_quaternius.py)

```bash
.venv/bin/python scripts/convert_quaternius.py \
  '/path/to/Universal Animation Library[Standard].zip' assets/animations/quaternius.motion.json
```

## M1 · 分層與外部動作

`MotionLibrary` 讀取宣告式資料，依選定模型的實際關節建立 `AnimationLibrary`。`MotionComposer` 連接基礎狀態機、上身 OneShot 和頭部 OneShot。同層新動作等舊動作淡出後才換骨骼遮罩。從中斷恢復時會尋回被中斷的時間點。基礎狀態繼續推進。角色的眼睛、臉部和嘴型各自保有後續控制權。[Godot AnimationTree](https://docs.godotengine.org/en/stable/tutorials/animation/animation_tree.html) · [程式入口](../apps/desktop/scripts/AnimationController.gd)

將 `*.motion.json` 放在一個目錄，設定 `ANGELA_MOTION_LIBRARY_DIR` 指向該目錄，再重新啟動。新的 ID 會出現在 F3 選單。每段動作宣告層級、秒數、骨骼語意遮罩和關鍵幀。手勢另可設定適用的基礎動作、優先級、淡入淡出時間與冷卻。執行時會檢查數值、資料大小、角色可用的骨骼和重名 ID。以下例子在待機及思考期間可用，播放一次後需等六秒才能再次觸發。[格式檢查](../apps/desktop/scripts/motion/MotionMetadata.gd) · [內建範例](../assets/animations/gestures.motion.json)

```json
{"version": 1, "motions": [{
  "id": "small_nod", "layer": "head", "duration": 0.8,
  "states": ["idle", "think"], "priority": 28, "cooldown": 6, "fade": 0.14,
  "mask": ["head"], "rotation_space": "anatomical_euler",
  "tracks": {"head": [[0, 0, 0, 0], [0.35, 8, 0, 0], [0.8, 0, 0, 0]]}
}]}
```

角度格式使用放鬆站姿的解剖方向與度數。`anatomical_quaternion` 使用靜止姿勢的旋轉差，每個關鍵幀為 `[秒,x,y,z,w]`。執行時按目標骨的 global rest 軸轉換到本地空間，可適應不同的骨骼 roll。外部的 base clip 若有 `hips_height`，每幀為 `[秒,軀幹長度比例]`。一般 FBX 或使用不同基準姿勢的動畫需要先對應關節並轉換。坐姿的進出混合為 0.65 秒，讓大幅度髖部高度變化有足夠過渡時間。這仍是姿態混合，完整的坐下／起身剪輯會在 M4 與座面接觸一起驗收。

## M2 · 程序化動作與狀態事件

1. AnimationTree 計算基礎姿態和兩個遮罩手勢。
2. Godot 的 SkeletonModifier3D 在混合後的姿態上加上呼吸、重心及視線偏移。眼球先對準目標，頭部慢速跟進，頭部手勢佔用該層時，會降低頭部的視線偏移。每次注視停留 0.11～0.25 秒。待機時移重心的間隔約 12～30 秒。
3. 可映射的 VRM 彈簧鏈由後置的 SpringBoneSimulator3D 接手。當前支援相連、無自訂中心與碰撞組的骨鏈。其餘已識別的獨立髮束、衣角可以使用限幅擺動。
4. 表情控制器合併情緒、隨機眨眼、模型提供的形變權重及實際語音嘴型。能量較高的情緒可加快眨眼，專注狀態可延長間隔。選取模型提供的同一形變只寫入一次。角色隱藏時會暫停渲染和程序動作。[Godot 骨骼修改順序](https://docs.godotengine.org/en/stable/classes/class_skeletonmodifier3d.html) · [程序動作](../apps/desktop/scripts/ProceduralMotion.gd)

Godot 在 WebSocket 握手宣告 `X-Angela-Features: avatar.behavior`。桌面適配層將既有聊天／工具活動與情緒轉成高階快照。新的快照可與既有 `avatar.state`、`avatar.emotion`、`avatar.action` 和語音事件共存。舊 WebSocket 和 JSON Lines 用戶端維持原本的事件序列。實際回話期間，手勢強度升至 0.5 可觸發一次 `explain`，仍需通過圖庫冷卻。連線中斷會清除注意力與預覽、淡出手勢、返回自然待機。人格、記憶及心理插件沿用既有實作。[協定](../packages/protocol/avatar.schema.json) · [桌面狀態轉接](../apps/desktop/scripts/AvatarBehaviorBridge.gd)

## M3、M4 的接口與驗收設計

| 階段 | 輸入、輸出與責任 | 預定測試 |
| --- | --- | --- |
| M3 BehaviorDirector | 讀取高階快照、說話／工作／互動旗標、閒置秒數、當前 base、手勢歷史及具有作用域的人格權重設定。輸出候選的 base 或每層至多一個手勢 ID，由 AnimationController 執行 | 固定種子與模擬時鐘推進 30 分鐘。比較相同種子的決策序列，在靜默區間允許持續不動，檢查冷卻與互斥，插入工作或提醒事件測試中斷、結束與恢復 |
| M3 UtilityScorer | 對 `MotionMetadata` 候選先套硬條件，再給上下文分數、近期重複懲罰與理由。Director 可在正分候選及安靜選項間加權抽樣。Debug Panel 的候選來源屆時接此輸出 | 相同候選在專注、閒置、發言時得到不同排序。檢查被遮罩或冷卻的項目不能選、角色參數可替換、沒有候選也能待機 |
| M4 IK、坐起與場景物件 | 接受角色局部座標的地面、座面、手部錨點與關節限制。在 base/手勢後解算接地及手部目標，再執行次級物理 | 用不同腿長、缺腳骨和無椅子的模型測試。檢查腳底高度、滑動距離、關節上限，同時檢查坐起動畫的反向切換及中斷 |
| M4 桌面移動 | `DesktopMotion` 向既有 KWin Bridge 提出限域移動。後續以已確認的步進量／時間驅動步態相位，負責轉身、靠近或遠離物件。保留現有視窗身分與螢幕邊界 | 私有 KWin 雙螢幕、分數縮放、跨邊界，取消與 ACK 遺失時停止步進，Bridge 不可用時留在原位，角色仍可回話。對另一個視窗的幾何做前後比對 |

建議的呼叫邊界如下。以下方法名稱供後續實作與測試共用。

```text
UtilityScorer.score(context, metadata, history, personality) → {eligible, score, reasons}
BehaviorDirector.decide(context, now_seconds, rng) → {base?, upper?, head?, next_check_seconds}
AnimationController.set_action(base_id) / play_gesture(id) → 既有的動作播放接口
IKController.solve(composed_pose, local_targets, joint_limits, delta) → 受限的骨骼偏移
DesktopMotion.request_walk() → accepted，walking_changed → 現有確認
M4 桌面步進回饋 → {request_id, actual_delta, elapsed_seconds, finished}
```

未來的 Director 可在狀態變化或預定時間到達時決策。候選全部冷卻或與工作互斥時，保留原姿態。分數、隨機種子與歷史只留在本機。M4 收到過期或取消請求的步進回饋時，應依請求 ID 丟棄，避免把位移算進下一步。

這兩個階段的候選評分、接地、物件互動與步態相位控制列入後續開發。本次 F3 顯示目前層的實測狀態，候選評分欄標示 M3。

## 驗收與人工觀察

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_motion_layers.py tests/integration/test_godot_desktop.py \
  tests/integration/test_desktop_websocket.py
ANGELA_TEST_KWIN=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_kwin_gaze.py tests/integration/test_kwin_motion.py \
  tests/integration/test_wayland_input_region.py tests/integration/test_wayland_desktop.py
```

- **M1**　在桌面用 F3 切換站立、行走和坐姿，觀察腰部與膝蓋的過渡。在走路時疊加攤手或抱胸，從角色正面查看手掌是否穿過胸甲、手肘是否碰到裝備。
- **M2**　把滑鼠從左右兩側移到另一個螢幕，再選回正或點頭。觀察眼睛和頭部的先後、嘴型與眨眼能否同時自然呈現。保持待機數分鐘，檢查呼吸是否過強、移重心是否過頻、髮尾是否穿肩。附件 VRM 另有坐下後十秒的髮尾偏移回歸測試，頭髮碰到肩甲仍需從渲染畫面觀察。自動測試量測關節角度、時間與形變權重，外觀仍需在指定角色和螢幕上判斷。

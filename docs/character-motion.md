# Angela 的角色動作

在桌寵視窗有焦點時按 **F3** 可開啟動作檢視。先選 `walk` 並播放，再分別選 `palm_up` 與 `tilt`。角色會保持步態，在同一段時間攤手和歪頭。面板顯示各層的剪輯、混合權重、剩餘冷卻、情緒、注意力與程序偏移。可切換滑鼠、固定視線目標或回正。按 × 或 Esc 結束預覽。獨立預覽也可以用 `.venv/bin/angela-desktop --standalone --action seated` 啟動。

## 實際資產與綁定

| 來源 | 實際內容 | 使用方式 |
| --- | --- | --- |
| 預設 Angela PMX 2.0 | 235 根骨骼、41 個臉部形變、3 組材質控制，包內沒有 VMD 或動畫剪輯 | 直接讀取原始 PMX 與貼圖，校正手臂的 A 字休息姿勢，再套用桌寵動作庫 |
| 公開佔位 GLB | 17 個蒙皮關節、7 個表情目標，沒有動畫剪輯 | 以語意骨名綁定，缺少的眼骨、手掌或腳掌軌會跳過 |
| 工作副本的 Angela VRM 1.0 | 157 個蒙皮關節、51 個 humanoid 映射、13 個預設表情、8 條 spring chain，沒有動畫剪輯 | 以 VRM humanoid 映射、表情綁定與彈簧鏈驅動 |
| Quaternius Universal Animation Library [Standard] | 附件的原地版 GLB 有 43 段剪輯，包含一段 T-pose | 採用 6 段。角色模型與原始下載檔分開存放。[作者與 CC0 授權](https://quaternius.com/packs/universalanimationlibrary.html) |

從附件匯入的基礎動作是 `idle`、`walk`、`formal_walk` 和 `seated`。上半身的 `explain` 與 `reach_forward` 取自交談和互動剪輯。其餘為項目內已有或新增的簡化姿態。目前桌寵的內建動作庫含 14 個基礎動作、9 個上身手勢和 3 個頭部手勢。坐姿可在沒有椅子的場景預覽。專案手作的 `stretch` 以雙側上臂、前臂和脊椎慢慢張開再放鬆，在 Playground 選取即可觀察；自主表演只會向具有脊椎和雙上臂映射的角色發布這個選項。

PMX 轉接器將眨眼與五個母音綁到原始日文形變。即時語音用音量驅動「あ」的張口幅度，工作臺可單獨試其他嘴型。工作及提醒會帶動 `発光_AL用` 的兩組綠色材質，`/線幅` 與 `/肌のつや` 可分別調整描邊與皮膚反光。八條長辮骨鏈由 Godot 彈簧驅動，SDEF 使用雙骨線性蒙皮近似。原檔的 MMD 剛體、關節碰撞及外部 AutoLuminous 特效沒有在桌寵內重播。[PMX 轉接器](../apps/desktop/scripts/AngelaPmx.gd)

可以用以下指令重建同一份動作資料。轉換工具以 15 Hz 取樣原剪輯的四元數，將未對應的中段脊椎旋轉併入下一個語意關節。髖部保留垂直位移，以模型靜止時的髖到頭距離換算高度。執行時 Godot 在取樣點間插值。載入 Angela PMX 時，轉接器會把她的手臂換算到這套動作使用的人形 T-pose 基準。[轉換工具](../scripts/convert_quaternius.py)

```bash
.venv/bin/python scripts/convert_quaternius.py \
  '/path/to/Universal Animation Library[Standard].zip' assets/animations/quaternius.motion.json
```

## M1 · 分層與外部動作

`MotionLibrary` 讀取宣告式資料，依選定模型的實際關節建立 `AnimationLibrary`。`MotionComposer` 連接基礎狀態機、上身 OneShot 和頭部 OneShot。預設先擷取已顯示姿態和速度，再切換同層 OneShot 與遮罩，讓骨骼偏移逐步歸零。一般優先級插入可以恢復被中斷的時間點，明確指定的替換會結束舊手勢。Playground 可切回原交叉淡化作對照。基礎狀態繼續推進。角色的眼睛、臉部和嘴型各自保有後續控制權。[Godot AnimationTree](https://docs.godotengine.org/en/stable/tutorials/animation/animation_tree.html) · [程式入口](../apps/desktop/scripts/AnimationController.gd)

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

1. 正式管線以手動時鐘推進 AnimationTree 的基礎姿態和兩個遮罩手勢，再求出慣性轉場後的局部姿態。
2. Godot 的 SkeletonModifier3D 在混合後的姿態上加上呼吸、重心及視線偏移。眼球先對準目標，頭部慢速跟進，頭部手勢佔用該層時，會降低頭部的視線偏移。每次注視停留 0.11～0.25 秒。待機時移重心的間隔約 12～30 秒。
3. 全身協調先分配胸、肩和骨盆的轉動，接著 IK 解算可用的手腳鏈，最後可映射的 VRM 彈簧鏈由後置的 SpringBoneSimulator3D 接手。當前支援相連、無自訂中心與碰撞組的骨鏈。其餘已識別的獨立髮束、衣角可以使用限幅擺動。
4. 表情控制器合併情緒、隨機眨眼、模型提供的形變權重及實際語音嘴型。能量較高的情緒可加快眨眼，專注狀態可延長間隔。選取模型提供的同一形變只寫入一次。角色隱藏時會暫停渲染和程序動作。[Godot 骨骼修改順序](https://docs.godotengine.org/en/stable/classes/class_skeletonmodifier3d.html) · [程序動作](../apps/desktop/scripts/ProceduralMotion.gd)

Godot 在 WebSocket 握手宣告 `avatar.behavior, speech.performance, autonomy.v1`。朗讀時從實際播放時鐘、該段文字、情緒與最終 PCM 的能量曲線挑選動作；文字模式可直接由語意觸發。斷線後返回待機。舊客戶端收到原有格式。[協定](../packages/protocol/voice.schema.json) · [狀態轉接](../apps/desktop/scripts/AvatarBehaviorBridge.gd)

## 目前的開發入口

[自然動作架構與研究](natural-motion.md) 記錄控制權、素材限制及決策。可在 [Playground](animation-playground.md) 進行中斷、接觸和跨幀率比較，新片段請依照[動作製作規範](motion-authoring.md)標記。後續可增加含明確足底接觸的轉身及坐起素材，再把步態相位接到 KWin 回報的實際位移。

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

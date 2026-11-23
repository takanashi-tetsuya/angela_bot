# Animation Playground

在專案根目錄執行以下指令，開啟獨立的 Godot 4.7.2 動畫工作視窗。啟動器會選用工作副本中的私人 Angela VRM，找不到時會載入公開 GLB。右上角顯示實際載入的檔名與骨骼數。

```bash
.venv/bin/angela-desktop --playground
```

要比較模型，可用 `--avatar assets/characters/placeholder/observatory.glb` 或傳入其他相容的人形 GLB／VRM 1.0。也可以在 Godot 編輯器開啟 AnimationPlayground.tscn，按 **F6** 單獨執行該場景。直接從 Godot 啟動時，預設使用公開模型，可設定環境變數 `ANGELA_AVATAR_PATH` 指定私人模型。[場景入口](../apps/desktop/playground/AnimationPlayground.tscn)

## 第一次試播

1. 在「動作」頁選「行走 · walk」，將上半身手勢設成「揮手 · wave」，按「播放一次」。播放期間拖動上半身權重，可比較相同步態下的揮手幅度。把滑鼠停在手勢名稱上可查看實際套用的骨骼遮罩。
2. 到「表情」頁選「開心」，調整強度。選擇原始 Blend Shape 可查看當下權重；勾選「手動控制此形變」後可鎖定該通道。逐一解鎖或清除全部，可讓眨眼、口型或表情控制器接手。
3. 切換「上半身」視角看臉部，或在預覽上按住左鍵旋轉、中鍵平移、滾輪縮放。「桌寵視角」使用正式桌寵的正交鏡頭與 350 × 288 取景比例，隱藏測試用地面。這個比例可隨預覽區等比放大。
4. 回到「動作」按暫停，再拖時間軸逐格附近來回看。暫停與停止只控制基礎動作，仍可查看疊加的單次手勢、呼吸和眨眼。停止會把基礎剪輯定位到開頭。取消上半身或頭部動作會讓該手勢淡出。

## 可用控制

| 部位 | 已接通的控制 |
| --- | --- |
| 基礎動作 | 按模型綁定結果列出剪輯，支援循環、單次、0.1～3 倍播放、暫停、停止、定位及過渡時間。還原按鈕使用來源與目的姿態的預設淡入淡出時間。速度控制作用於 AnimationTree，程序化呼吸與眨眼沿用自然時間。 |
| 上半身、頭部 | 各自選擇 OneShot、播放、取消、調整 0～100% 權重。實際權重會隨淡入淡出變化。面板顯示不能播放的原因，包括基礎姿態不符、優先級及剩餘冷卻。 |
| 面部 | 預設情緒、0～1 強度、逐網格的原始形變。缺少形變的項目停用，能借用的表情則顯示來源。多個無衝突的通道可同時鎖定。已標注為互斥的情緒通道以最後調整者優先，未帶語義的形變組合需由開發者目視判斷。 |
| 品質 | 從當前模型已綁定的基礎、上身與頭部動作安排雙動作測試，指定接管時間或立即中斷。可以分別關閉慣性轉場、協調、IK、微動作及次級運動，並從固定初態重播 A～E。 |
| 預覽 | 正面全身、側面、背面、上半身、桌寵取景、自由鏡頭、地面格線、FPS、模型與骨骼數。 |

兩個驗收模型都可綁定 11 個基礎動作、9 個上半身手勢和 3 個頭部手勢。兩者均缺少轉身剪輯，選單會標示「未提供」。鏡頭轉到側面只改變觀察方向。私人 VRM 有 60 個原始形變，公開 GLB 有 7 個，兩者的「好奇」都借用驚訝形變。新增已授權的 `*.motion.json` 可沿用 `ANGELA_MOTION_LIBRARY_DIR`，重啟後即會列入選單。[動作來源、格式與授權](character-motion.md)

工作臺只實例化正式 Avatar 場景。MotionPanel 讀取模型專用的 MotionLibrary，使用 AnimationController 與 MotionComposer 的原生狀態機、時間節點及 OneShot 遮罩。ExpressionPanel 走角色既有的高階事件接口，由 ExpressionController 統一寫入所有形變。舞台只控制鏡頭、地面與畫面更新。啟動器在暫存專案套用獨立視窗設定，直接進入 Godot，無須啟動聊天、語音、WebSocket 或 KWin Bridge。[啟動器](../apps/desktop/launcher.py) · [Godot 的專案設定覆寫](https://docs.godotengine.org/en/stable/classes/class_projectsettings.html)

## 回歸與視覺驗收

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_animation_playground.py tests/integration/test_motion_transport.py \
  tests/integration/test_playground_expression.py tests/integration/test_motion_layers.py \
  tests/integration/test_godot_desktop.py tests/integration/test_motion_quality.py
```

測試使用正式骨架，比對 0%、50%、100% 的上臂或前臂旋轉與未受遮罩影響的腿，並檢查暫停定位、切換、冷卻、中斷與恢復、缺骨降級、實際形變及獨立啟動。整體場景測試從選單載入外部測試動作，組合行走、揮手和開心，並切換至桌寵取景。私人模型案例可用本機的 `local_assets/Angela-Balzac.vrm` 執行。

人工驗收時，從正面與側面觀察手掌是否穿過胸甲、揮手取消時手肘是否跳動、由站姿轉坐姿時髮尾是否穿肩。用上半身視角檢查高強度情緒、眨眼和嘴型疊加是否協調。選桌寵視角與日常桌寵並排，比對頭頂、腳底留白及角色比例。

## 品質頁的操作

1. 進入「品質」，選起始動作 `wave`、接續動作 `fold_arms`，將「開始接續的時間」設為 0.55 秒，點「從頭播放這組動作」。面板重建正式角色、清除 OneShot 與彈簧歷史，預熱 0.5 秒再開始。也可在任意時刻點「立即打斷」。跨層配對沿用正式遮罩，因此頭部與上身可以並行。
2. 關閉「慣性轉場」重播同一組。逐一切換全身協調、手腳 IK、呼吸與微動作、髮衣次級運動，比較它們的貢獻。預覽 FPS 是上限，視窗垂直同步和硬體會影響實際 FPS。離線測試使用 Godot 固定模擬步長。
3. 選擇要觀察的骨骼並顯示骨架。金色圓點和名稱對應所選關節，紫色十字是已啟用的手部 IK 目標，青色十字是鎖定的腳部錨點。面板列出相對 rest 的局部旋轉向量、角速度、基礎與手勢剪輯、各層混合權重、階段、接觸及峰值所在骨骼。公開佔位模型的手與腳末端沒有對應角色骨，可用的測量隨模型而異。
4. 「自然度測試」內可選 A～E。「錄製所選骨骼」會保留每幀的時間、角度和速度，最多 20,000 幀。完成後會保留該次測量結果，可用「匯出診斷 JSON」保存。新的序列會重新初始化，匯出前請保留要比較的結果。

檢查跨幀率重播、故障注入、前後數據及當前量測範圍，可參閱[自然度測試與基準](animation-quality.md)。自由編輯事件 JSON、完整動作資產瀏覽與匯入，仍屬後續開發項目。

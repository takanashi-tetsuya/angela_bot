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

## P1 功能與界線

| 部位 | 已接通的控制 |
| --- | --- |
| 基礎動作 | 按模型綁定結果列出剪輯，支援循環、單次、0.1～3 倍播放、暫停、停止、定位及過渡時間。還原按鈕使用來源與目的姿態的預設淡入淡出時間。速度控制作用於 AnimationTree，程序化呼吸與眨眼沿用自然時間。 |
| 上半身、頭部 | 各自選擇 OneShot、播放、取消、調整 0～100% 權重。實際權重會隨淡入淡出變化。面板顯示不能播放的原因，包括基礎姿態不符、優先級及剩餘冷卻。 |
| 面部 | 預設情緒、0～1 強度、逐網格的原始形變。缺少形變的項目停用，能借用的表情則顯示來源。多個無衝突的通道可同時鎖定。已標注為互斥的情緒通道以最後調整者優先，未帶語義的形變組合需由開發者目視判斷。 |
| 預覽 | 正面全身、側面、背面、上半身、桌寵取景、自由鏡頭、地面格線、FPS、模型與骨骼數。 |

兩個驗收模型都可綁定 11 個基礎動作、9 個上半身手勢和 3 個頭部手勢。兩者均缺少轉身剪輯，選單會標示「未提供」。鏡頭轉到側面只改變觀察方向。私人 VRM 有 60 個原始形變，公開 GLB 有 7 個，兩者的「好奇」都借用驚訝形變。新增已授權的 `*.motion.json` 可沿用 `ANGELA_MOTION_LIBRARY_DIR`，重啟後即會列入選單。[動作來源、格式與授權](character-motion.md)

工作臺只實例化正式 Avatar 場景。MotionPanel 讀取模型專用的 MotionLibrary，使用 AnimationController 與 MotionComposer 的原生狀態機、時間節點及 OneShot 遮罩。ExpressionPanel 走角色既有的高階事件接口，由 ExpressionController 統一寫入所有形變。舞台只控制鏡頭、地面與畫面更新。啟動器在暫存專案套用獨立視窗設定，直接進入 Godot，無須啟動聊天、語音、WebSocket 或 KWin Bridge。[啟動器](../apps/desktop/launcher.py) · [Godot 的專案設定覆寫](https://docs.godotengine.org/en/stable/classes/class_projectsettings.html)

## 回歸與視覺驗收

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/integration/test_animation_playground.py tests/integration/test_motion_transport.py \
  tests/integration/test_playground_expression.py tests/integration/test_motion_layers.py \
  tests/integration/test_godot_desktop.py
```

測試使用正式骨架，比對 0%、50%、100% 的上臂或前臂旋轉與未受遮罩影響的腿，並檢查暫停定位、切換、冷卻、中斷與恢復、缺骨降級、實際形變及獨立啟動。整體場景測試從選單載入外部測試動作，組合行走、揮手和開心，並切換至桌寵取景。私人模型案例可用本機的 `local_assets/Angela-Balzac.vrm` 執行。

人工驗收時，從正面與側面觀察手掌是否穿過胸甲、揮手取消時手肘是否跳動、由站姿轉坐姿時髮尾是否穿肩。用上半身視角檢查高強度情緒、眨眼和嘴型疊加是否協調。選桌寵視角與日常桌寵並排，比對頭頂、腳底留白及角色比例。

## 後續階段與驗收條件

| 階段 | 接入點 | 驗收 |
| --- | --- | --- |
| **P2 動畫調試** | 以 Skeleton3D 實際映射畫出骨骼與名稱。讀取 Composer 的各層剪輯、時間、權重、優先級、已解析的遮罩，以及程序化控制器的執行順序。接入視線目標、眼頭幅度、眨眼與呼吸控制。IK 控件由正式解算器及角色骨骼能力決定可用性。資產檢視器整合來源、授權、重新載入及驗證錯誤。 | 對不同骨架回放相同剪輯，標示重疊骨骼與合成順序，確認缺少眼骨、手腳或 IK 時的降級。以已知目標量測視線方向，結合人工檢查穿模。 |
| **P3 自主行為** | 實作正式 BehaviorDirector 與 UtilityScorer 後，讓 Manual／Automatic 共用它的上下文、可注入時鐘及亂數種子。介面顯示候選分數、冷卻、理由與中斷紀錄。 | 同一時鐘、輸入、種子產生相同序列。涵蓋長時間安靜待機、冷卻、互斥、高優先級打斷，以及切回手動後保留使用者選擇。 |
| **P4 事件回放** | 依正式 JSON 協定驗證輸入，送入 Avatar 的事件入口。加入帶時間的序列、儲存、載入、錯誤定位及模擬 Core 斷線／恢復。 | 合法事件與正式用戶端產生相同角色狀態。非法 JSON 或 payload 顯示錯誤且保留舊狀態。測試回放中斷、斷線回待機、重連與重新播放的一致性。 |

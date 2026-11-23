# 桌寵動畫及效能

角色持續呼吸、眨眼、追蹤視線及轉移重心。骨架若有對應節點，肩膀會隨呼吸有小幅度動作，裙襬或圍巾會隨步伐擺動，工作和提醒時會抬起手部並展開裝備鉸鏈。運動在 Godot 內計算，使用者的模型檔維持原樣。

附件的裙襬綁定 `Skirt` 骨，衣裝燈光使用模型原有的 `Suit accents` 材質。該附件的機械裝備與手部蒙皮相連，活動時會隨手勢移動，燈光會改變亮度與色調。公開佔位角色的圍巾尾端及手腕感測器分別有獨立的 `ScarfRoot` 和 `SensorHinge` 骨。其餘模型可提供 `CoatHem`、`VisorHinge` 或 `EquipmentHinge`。缺少配件時仍可使用其餘姿態。燈光變化只套用在角色實例的材質副本上。[局部姿態](../apps/desktop/scripts/LocalPose.gd) · [材質驅動](../apps/desktop/scripts/SuitLights.gd)

| 狀態 | 幀率上限 | 角色行為 |
| --- | ---: | --- |
| 待機 | 12 FPS | 保留呼吸、眨眼、重心和頭髮擺動 |
| 思考 | 15 FPS | 以低幀率呈現思考姿勢和自然動作 |
| 對話、行走、裝備或近期鍵鼠輸入 | 48 FPS | 使用完整動作混合與音訊嘴型 |
| 角色隱藏、視窗最小化或 Wayland 暫停繪製 | 10 FPS | 暫停 3D 子視窗、動畫樹、骨架修正及表情更新，保留 UI 與事件處理 |

按鍵、滑鼠移動或點按會短暫切換至互動幀率。重新顯示時恢復最新的動作狀態。Wayland 合成器在視窗遭遮擋或暫停時可停止提供影格，Godot 也可透過自己的視窗狀態偵測最小化。[幀率控制](../apps/desktop/scripts/AvatarFrameRate.gd) · [Godot 4.7.2 Wayland 實作](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/linuxbsd/wayland/display_server_wayland.cpp#L1278)

## 量測方式

在 Linux 的 KDE Wayland 工作階段執行下列指令。預設測試時間為十分鐘，切換為八小時可使用 `--seconds 28800`。測試會暫時顯示一個桌寵並輪流切換待機、思考、工作、說話與隱藏五種狀態。真正語音模型與 Chatbot 的資源需求應獨立量測。

```bash
.venv/bin/python scripts/profile_desktop.py --avatar local_assets/Angela-Balzac.vrm --seconds 600 --report /tmp/angela-render.json
```

報告以約一秒的間隔採樣程序 RSS、Godot 主迴圈影格數及 Linux DRM 提供的該程序 gfx 引擎累計時間。每次切換狀態後捨棄第一秒，再計算各狀態的幀率和 GPU 忙碌百分比中位數。隱藏時的幀率代表服務主迴圈，角色的 3D 子視窗已停用。驅動若缺少每程序 GPU 計數器，報告該欄會是 null。[量測程式](../scripts/profile_desktop.py) · [Linux DRM 每程序統計](https://docs.kernel.org/gpu/drm-usage-stats.html)

## 實測

在 125% 縮放的隔離 KWin 輸出上，使用附件角色與 Radeon 780M 各量測 36 秒。角色的 3D 渲染解析度從 350 × 288 提高到 657 × 540 並啟用 2× MSAA 後，兩次的待機中位數均為 12 FPS，工作與說話均為 48 FPS。工作階段的 GPU gfx 使用率中位數分別為 7.4% 和 7.5%，Godot 的 RSS 峰值分別為 359.7 和 359.5 MiB。兩次量測均包含從 GPU 讀取畫面透明度與更新滑鼠輸入區的成本。

本機 KDE Wayland、Godot 4.7.2、Radeon 780M 使用附件角色連續跑五種狀態共 45 秒，渲染程序 RSS 峰值為 374.8 MiB。

| 狀態 | 實測幀率中位數 | Angela 的 gfx 引擎忙碌時間中位數 |
| --- | ---: | ---: |
| 待機 | 12.0 FPS | 1.86% |
| 思考 | 15.0 FPS | 2.21% |
| 工作 | 48.0 FPS | 7.32% |
| 說話 | 48.0 FPS | 9.52% |
| 隱藏角色 | 10.0 FPS | 0.12% |


另在獨立 KWin Wayland 工作階段使用同一張實體 Radeon 780M 與附件角色，連續運行十分鐘，完成八輪狀態切換。五種狀態依表格順序量得 12、15、48、48、10 FPS，對應的 GPU 忙碌時間中位數為 1.805%、2.257%、7.207%、9.529%、0.113%。啟動後第 15～30 秒及最後 15 秒的 RSS 中位數均為 375.7 MiB，全程採樣峰值亦為 375.7 MiB。這次記錄的時間範圍是十分鐘，八小時運行仍待實測。

使用全新資料目錄，在獨立 KWin Wayland 工作階段以 `angela-desktop --avatar local_assets/Angela-Balzac.vrm` 冷啟動真實桌寵。Godot 與 Python Core 的同一條本機連線持續 40.1 秒，超過用戶端的五秒握手期限。連線後第 5～40 秒採得 36 筆 RSS，**Python 啟動器與 Core 共用程序的中位數為 67.3 MiB，Godot 渲染程序為 379.7 MiB**。啟動器直接建立 DesktopAgent，因此兩者只有一個 PID。測試期間沒有送出對話或語音，AI 模型尚未載入，音訊使用 Godot 的虛擬輸出。程序 RSS 包含共享頁面，加總時可能重複計算。[啟動器](../apps/desktop/launcher.py) · [連線握手](../apps/desktop/scripts/EventClient.gd)

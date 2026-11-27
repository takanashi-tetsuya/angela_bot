# 螢幕代理工作臺

從專案根目錄啟動工作臺，在右側選「螢幕代理」。預設回放使用模擬顯示器 SIM-1，角色沿用 Animation Playground 正在顯示的 VRM 或 GLB。這個分頁可在聊天 Core、Wayland 分享和 KWin Bridge 都關閉時運行。

```bash
.venv/bin/angela-desktop --playground
```

## 回放一次探索

1. 按「單步」進到物件事件。預覽區在模擬來源座標畫出物件框，面板列出匿名 ID、類別與信心。預設案例在右下方放了一張圖表，左側是一份文件。
2. 繼續單步可看見規劃器選出的觀察、接近和檢視動作。金圈指出目標。查看轉身、蹲下等需要時間的效果時，按「播放」讓事件依時間進行。姿態使用角色模型實際支援的技能，缺少動作會顯示原因。
3. 回放到檢視圖表時的點擊事件，觀察角色的受驚反應和後續取消事件。發言事件只呈現日語發言意圖。實際桌面移動和聲音分別由 KWin 與語音整合測試驗證。
4. 「暫停」會停止派送新事件，可保留當前畫面觀察角色微動作。「重設」則回到第一筆並釋放這次回放的姿態與目標。切換分頁也會釋放角色控制。

若要重建案例，使用下列命令，在分頁按「載入回放」選取輸出。Python 程式將模擬觀察送進正式的 DesktopWorld、VisualAttentionController 與 Exploration，匯出其決策。Godot 讀取已驗證的高階事件，將技能與觸碰交給正式角色的 EmbodiedSkills。[回放產生器](../services/perception/replay.py) · [角色技能](../apps/desktop/scripts/EmbodiedSkills.gd)

```bash
.venv/bin/python -m services.perception.replay --seed 4 --output /tmp/angela-screen-playground.json
```

回放 v1 包含依秒數遞增排列的 `frames`。同一時間可有多筆，按照檔案內順序派送。每筆由 `at`、`kind` 和 `data` 組成。物件框使用相對於來源畫面的左、上、右、下邊界，技能目標使用來源內的 x、y，數值介於 0 和 1。工作臺會驗證必要欄位、邊界與時間，顯示有問題的事件編號。重播只需要物件類別、位置、信心和高階動作資料。[回放閱讀器](../apps/desktop/playground/panels/ScreenAgentPanel.gd)

## 在正式桌寵選擇觀察範圍

點角色打開聊天，再按標題列「感知」。選擇視窗或螢幕、以百分比指定觀察邊界，再按「開始」，由 KDE 顯示系統授權選擇器。開啟設定框本身會顯示狀態，不會提出擷取要求。

桌寵重新連線時，會從後端讀回上次選的來源類型、觀察範圍和排除清單。面板把邊界顯示到 0.1%，保留後端給的完整座標精度。要開始新的觀察仍需主動按「開始」並完成授權。

排除清單接受應用程式 ID 與星號，例如 `org.example.*`。設定排除條件時請選單一視窗。若系統無法確認選到的視窗屬於哪個程式，會拒絕這次分享。選整個螢幕時無法個別排除視窗。授權進行中或正在觀察時，收合聊天也能在角色下方看到狀態按鈕。點它可查看範圍與排除條件，並「暫停」或「撤銷」。重新開啟使用新的系統授權流程。[授權與讀取](../services/perception/portal.py) · [桌寵控制](../apps/desktop/scripts/PerceptionControls.gd)

## 重跑驗收

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest \
  tests/perception/test_screen_playground.py tests/integration/test_animation_playground.py
```

測試從 Python 匯出正式規劃器回放，交給 Godot 使用正式骨架單步執行，再測試非法目標、歸零與離開分頁。桌面控制案例會確認僅按「開始」才送出要求、觀察邊界轉成協定的 x/y/寬/高、排除條件和狀態指示正確，以及修改中的無效範圍不會阻擋暫停或撤銷。人工檢查可從側面觀察轉身與下蹲時的連續性，以及觸碰打斷後視線回到使用者的速度。

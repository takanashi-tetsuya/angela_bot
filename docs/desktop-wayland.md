# KDE Wayland 桌寵

在 KDE Plasma 的 Wayland 工作階段使用 Godot 4.7.2 stable。啟動器指定原生 Wayland 驅動，將角色、輸入框、聊天記錄和工具核准對話框放在同一個頂層視窗。工作副本中可直接用下列指令試用。

```bash
.venv/bin/angela-desktop --standalone --action think --emotion happy
.venv/bin/angela-desktop --mock --kwin-movement
.venv/bin/angela-desktop --kwin-movement
```

## 視窗與拖曳

桌寵以透明、無系統標題列的視窗啟動，聊天區預設收起。單擊角色可開關聊天，聊天框的 × 或 Esc 會收起對話並讓角色留在桌面。要結束桌寵，可在 Angela 視窗有焦點時按 KDE 的關閉視窗快捷鍵（預設 Alt+F4）。需要批准的操作仍會顯示獨立的核准對話框。啟動器對 Godot 設定 `GODOT_WAYLAND_DISABLE_LIBDECOR=1`，讓它直接與 KWin 協商視窗裝飾。這項設定只作用於本次啟動的 Godot 程序。[Godot Wayland 的 libdecor 行為](https://github.com/godotengine/godot/issues/125570)

若要設定初始位置、置頂與工作列行為，可在 KDE「系統設定 → 視窗管理 → 視窗規則」匯入專案的 `infra/kwin/angela.kwinrule`，按「套用」，再開啟桌寵。wheel 安裝的規則位於 Python 安裝前綴下的 `share/angela/kwin/`。規則將 Angela 放在邏輯座標 (48, 64)，設為置頂並從工作列隱藏。初始位置可按桌面配置修改。手動拖曳時按住角色區中央，移到目標位置再放開。輸入、傳送和核准各有自己的點擊區。

按住左鍵移動超過拖曳門檻時，Godot 呼叫 `Window.start_drag()`，KWin 依該次按鍵的 Wayland serial 接手移動。頂層視窗無法透過 Godot 的 Wayland 座標 setter 自行選擇全域位置。視窗規則的匯入由使用者在自己的桌面上執行。[Godot 4.7.2 Wayland 實作](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/linuxbsd/wayland/display_server_wayland.cpp#L1057)

Godot 會先提交空白的 Wayland surface，再發佈 app_id。啟動器在私人暫存目錄為引擎建立固定名稱 `org.angela.Desktop`，讓 KWin 首次設定視窗時便能辨識它。規則比對完整的程式名稱與 app_id 組合，並限定普通視窗。直接以系統的 `godot` 執行專案時，仍可預覽角色，完整的視窗規則需透過 `angela-desktop` 啟動。[KWin 的初始規則處理](https://github.com/KDE/kwin/blob/v6.7.5/src/xdgshellwindow.cpp#L1335) · [Godot 的原生 app_id](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/linuxbsd/wayland/display_server_wayland.cpp#L83)

## 跨螢幕視線

在 KDE Wayland 上啟動桌寵後，Angela 的頭部與眼睛會跟隨整個桌面上的滑鼠，包括相鄰螢幕。啟動器為這個 Godot 程序載入唯讀的 KWin 腳本，依它自己的視窗位置與尺寸換算滑鼠的相對位置。每個程序的私人暫存通道只保留最新一筆量化結果，結束時會卸載腳本、刪除通道。視線在本機計算，由 Godot 依角色頭部骨骼的位置平滑轉動。使用 `--no-screen-gaze` 可切回視窗內追蹤。在其他桌面環境也會沿用視窗內追蹤。[KWin 視線腳本](../services/desktop_bridge/kwin/gaze.js) · [雙螢幕實測](../tests/integration/test_kwin_gaze.py)

## 角色與測試指令

`--avatar /path/to/character.vrm` 可載入 VRM 1.0，或改選內嵌資源的人形 GLB。啟動器先找本機 `local_assets/Angela-Balzac.vrm`，缺少模型時載入公開的 `assets/characters/placeholder/observatory.glb`。GLB 可用 VRM 人形角色名稱對應骨骼，例如 `hips`、`head` 和 `leftUpperArm`。表情可透過 VRM preset 的 morphTargetBinds 或 GLB 同名 Blend Shape 對應。模型只交給本機 Godot。

角色依所在螢幕的實體像素尺寸，每軸以 1.5 倍解析度繪製 3D 畫面，套用 2× MSAA，再縮回原來的角色區。以 125% 縮放為例，350 × 288 的角色區約佔 438 × 360 個實體像素，內部渲染為 657 × 540。聊天文字沿用主視窗的螢幕密度，點擊輪廓取自最終合成畫面。[角色渲染](../apps/desktop/scripts/AvatarController.gd)

`AnimationPlayer` 和 `AnimationTree` 混合 idle、walk、think、speak、work、remind 和 confused。眨眼、呼吸、視線、頭部轉動、自然姿勢與髮束擺動在本機更新。頭髮使用程序化骨骼擺動，材質由 Godot 匯入。表情接受 neutral、happy、sad、angry、surprised 和 confused；可用的變形依模型而異。場景和嘴型測試直接讀取實際骨骼及 Blend Shape 權重。

獨立模式可搭配 `--action`、`--emotion` 預覽。Mock 模式在對話框輸入 `/action walk` 或 `/emotion confused` 可測試整條 WebSocket 路徑。一般文字會觸發思考、顯示回覆，以及說話與表情動畫。真實模式沿用既有模型與心理插件，並保留原有的記憶和送達流程。

點一下角色下方的麥克風即可用中文連續交談，再點一下結束。打開聊天框後，同一個按鈕會移到標題列。聊天框內的「日語錄音」和「連續」使用日語，勾選「朗讀」可播放文字回覆並同步嘴型。開發工具由鍵盤輸入 `/dev` 或工具選單啟動。[語音操作與測試](voice.md)

## 自主移動

`--kwin-movement` 啟用獨立的本機 Desktop Bridge。它用工作階段 D-Bus 載入隨安裝提供的固定 KWin 腳本，只綁定啟動器剛產生的 Godot PID、精確 app_id `org.angela.Desktop` 和該原生主視窗的內部 ID。比對不唯一時略過。Godot 經每次啟動專屬的私人目錄提出 walk 或 cancel。Bridge 只接受該次 KWin D-Bus 擁有者提供的視窗和工作區尺寸。

每次行走至多 96 個邏輯像素，每步至多 12 像素，間隔至少 120 毫秒。行走只在所在螢幕的可用工作區內進行。腳本在移動前重新核對視窗、位置和邊界，幾何或顯示器變更會終止這次行走。Godot 收到已移動的確認後才播放步行動畫。視窗手動拖曳、調整大小或最小化時不執行位移。關閉桌寵時，啟動器卸載腳本並清理通道。介面沒有命令字串、絕對座標或任意視窗選擇器。[KWin 腳本](../services/desktop_bridge/kwin/motion.js) · [移動限制](../services/desktop_bridge/motion.py)

啟用移動後，閒置角色每 30 秒嘗試短程散步。AI 在思考或說話期間提出的 `walk` 會等待角色回到閒置；有待核准的動作或輸入框正在編輯時也會等待。Bridge 令兩次成功請求至少相隔 5 秒。使用者可以手動拖到另一個螢幕，之後的散步會使用該輸出的工作區。KWin 若無法確認原生 xdg-toplevel 身分，就略過移動。[KWin 腳本 API](https://develop.kde.org/docs/plasma/kwin/api/)

## 透明區滑鼠穿透

每次繪製完成後，桌寵會讀取包含角色、聊天和嵌入式核准視窗的最終畫面。原生擴充依 alpha 找出可見區域，把各區段登記到 Angela 自己的 Wayland surface。KWin 會把其餘位置的點擊送給後方視窗；對話收起時，原本顯示輸入框的位置也可點穿。[輸入區擴充](../apps/desktop/native/wayland_region.cpp) · [Wayland 輸入區協定](https://wayland.freedesktop.org/docs/html/apa.html#protocol-spec-wl_surface-request-set_input_region)

Wayland 的輸入區採整數邏輯像素。分數縮放時，只有覆蓋範圍內所有畫素的 alpha 都大於零，該邏輯像素才會接收點擊。這會把角色最細、可見與透明混合的邊緣留給下方視窗。Godot 的內容延展至整張緩衝區，避免 125% 縮放時因寬度四捨五入畫出一條黑線。[畫面與縮放換算](../apps/desktop/scripts/WaylandInputRegion.gd)

使用 `angela-desktop` 啟動 Linux 圖形版時，啟動器會在私人暫存目錄用 Godot 4.7.2 產生對應的 GDExtension 標頭，並使用本機 C++17 編譯器與 libwayland-client 建置擴充。Ubuntu 的建置依賴為 `g++` 與 `libwayland-dev`。[本機建置入口](../apps/desktop/wayland_input.py)

## 重跑驗收

```bash
GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_godot_desktop.py tests/integration/test_desktop_websocket.py
ANGELA_TEST_KWIN=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest tests/integration/test_wayland_desktop.py tests/integration/test_wayland_input_region.py tests/integration/test_kwin_motion.py tests/integration/test_kwin_gaze.py
```

穿透驗收在桌寵後方開啟另一個 Wayland 客戶程式，讓它記錄實際收到的點擊。測試於 100%、125% 與 200% 縮放點擊角色、輪廓內洞、聊天輸入欄，以及收起對話後原本的面板位置。125% 的合成截圖另逐邊檢查透明度。[點擊投遞測試](../tests/integration/test_wayland_input_region.py) · [合成截圖測試](../tests/integration/test_wayland_desktop.py)

本機 KDE Wayland 工作階段有一個 2560 × 1600 的啟用輸出，縮放 125%。正式啟動器已在這個桌面以 Radeon 780M 顯示附件角色並正常結束。

第二組測試需要 KWin、D-Bus、kscreen-doctor、qdbus6、Spectacle、wayland-scanner、KDE Plasma 協定檔與 OpenGL 及建立本機 socket 的權限，會建立獨立的虛擬顯示器和工作階段。在 KWin 6.7.5 的兩個虛擬輸出另外實測了附件模型的跨螢幕拖曳。測試滑鼠在角色上按下，Godot 發出帶該按鍵 serial 的 xdg_toplevel.move。移至第二個輸出後，KWin 回報縮放由 100% 改成 200%，同一視窗的渲染尺寸從 350 × 500 變為 700 × 1000，兩側透明角落的 alpha 均為 0。此項測試使用虛擬輸出和軟體渲染。實體顯示器的佈局、面板保留區及顯示卡驅動仍以本機桌面為準。

移動測試同時建立兩個有相同固定識別的原生 Angela 視窗。兩者初始皆在 (48, 64)，KWin 回報置頂、隱藏工作列與無邊框三項均生效。第一個視窗實際從聊天框送出 `/action walk` 給本機 Mock，分八步走到 (144, 64)，閒置 30 秒後自行走回。兩次行走均觸發角色的 walk 與 idle 動畫，第二個視窗維持原位。[可重跑的整合測試](../tests/integration/test_kwin_motion.py)

真實 Core 也在獨立資料目錄接上本機 llama.cpp 的 Qwen3.5-9B，透過 WebSocket 傳送普通中文問候。模型實際生成回覆，前後收到思考、說話開始、文字、說話結束與回到閒置的事件。此模型只用於驗收，桌面沿用專案原有的模型路由。

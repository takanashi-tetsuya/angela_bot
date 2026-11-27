# KDE Wayland 桌寵

在 KDE Plasma 的 Wayland 工作階段使用 Godot 4.7.2 stable。啟動器指定原生 Wayland 驅動，將角色、輸入框、聊天記錄和工具核准對話框放在同一個頂層視窗。從原始碼目錄可直接用下列指令試用。

```bash
.venv/bin/angela-desktop --standalone --action think --emotion happy
.venv/bin/angela-desktop --mock --kwin-movement
.venv/bin/angela-desktop --kwin-movement
```

## 視窗與拖曳

桌寵以透明、無系統標題列的視窗啟動，聊天區預設收起。單擊角色可開關聊天，聊天框的 × 或 Esc 會收起對話並讓角色留在桌面。要結束桌寵，可在 Angela 視窗有焦點時按 KDE 的關閉視窗快捷鍵（預設 Alt+F4）。需要批准的操作仍會顯示獨立的核准對話框。啟動器對 Godot 設定 `GODOT_WAYLAND_DISABLE_LIBDECOR=1`，讓它直接與 KWin 協商視窗裝飾。這項設定只作用於本次啟動的 Godot 程序。[Godot Wayland 的 libdecor 行為](https://github.com/godotengine/godot/issues/125570)

啟動器會請 KWin 把角色視窗保持在一般應用程式上方，切換焦點到其他程式後仍然置頂。這項設定獨立於跨螢幕視線與自主移動，依 Godot 程序 PID、原生視窗類型和完整 app_id 辨識桌寵。Animation Playground 保留一般視窗行為。鎖定畫面與其他系統覆蓋層由 KWin 管理。[置頂腳本](../services/desktop_bridge/kwin/keep_above.js) · [KWin 腳本 API](https://develop.kde.org/docs/plasma/kwin/api/)

若要設定初始位置與工作列行為，可在 KDE「系統設定 → 視窗管理 → 視窗規則」匯入專案的 `infra/kwin/angela.kwinrule`，按「套用」，再開啟桌寵。wheel 安裝的規則位於 Python 安裝前綴下的 `share/angela/kwin/`。規則將 Angela 放在邏輯座標 (48, 64)，設為置頂並從工作列隱藏。初始位置可按桌面配置修改。手動拖曳時按住角色區中央，移到目標位置再放開。輸入、傳送和核准各有自己的點擊區。

按住左鍵移動超過拖曳門檻時，Godot 呼叫 `Window.start_drag()`，KWin 依該次按鍵的 Wayland serial 接手移動。頂層視窗無法透過 Godot 的 Wayland 座標 setter 自行選擇全域位置。視窗規則的匯入由使用者在自己的桌面上執行。[Godot 4.7.2 Wayland 實作](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/linuxbsd/wayland/display_server_wayland.cpp#L1057)

Godot 會先提交空白的 Wayland surface，再發佈 app_id。啟動器在私人暫存目錄為引擎建立固定名稱 `org.angela.Desktop`，讓 KWin 首次設定視窗時便能辨識它。規則比對完整的程式名稱與 app_id 組合，並限定普通視窗。直接以系統的 `godot` 執行專案時，仍可預覽角色，完整的視窗規則需透過 `angela-desktop` 啟動。[KWin 的初始規則處理](https://github.com/KDE/kwin/blob/v6.7.5/src/xdgshellwindow.cpp#L1335) · [Godot 的原生 app_id](https://github.com/godotengine/godot/blob/4.7.2-stable/platform/linuxbsd/wayland/display_server_wayland.cpp#L83)

## 跨螢幕視線

在 KDE Wayland 上啟動桌寵後，Angela 的頭部與眼睛會跟隨整個桌面上的滑鼠，包括相鄰螢幕。啟動器為這個 Godot 程序載入唯讀的 KWin 腳本，依它自己的視窗位置與尺寸換算滑鼠的相對位置。每個程序的私人暫存通道只保留最新一筆量化結果，結束時會卸載腳本、刪除通道。KWin 使用固定格式傳送相對座標，每次取樣可獨立送出，單筆傳送錯誤後，下一次取樣仍會更新視線。視線在本機計算，由 Godot 依角色頭部骨骼的位置平滑轉動。使用 `--no-screen-gaze` 可切回視窗內追蹤。在其他桌面環境也會沿用視窗內追蹤。[KWin 視線腳本](../services/desktop_bridge/kwin/gaze.js) · [雙螢幕實測](../tests/integration/test_kwin_gaze.py)

## 角色與測試指令

`--avatar /path/to/character.vrm` 可載入 VRM 1.0，或改選內嵌資源的人形 GLB。啟動器優先讀取 `assets/characters/05)アンジェラ・バルザック/アンジェラ・バルザック/アンジェラ.pmx` 和同目錄的貼圖，其次選用 `local_assets/Angela-Balzac.vrm`，最後載入公開的 `assets/characters/placeholder/observatory.glb`。GLB 可用 VRM 人形角色名稱對應骨骼，例如 `hips`、`head` 和 `leftUpperArm`。表情可透過 VRM preset 的 morphTargetBinds 或 GLB 同名 Blend Shape 對應。模型只交給本機 Godot。

角色依所在螢幕的實體像素尺寸，每軸以 1.5 倍解析度繪製 3D 畫面，套用 2× MSAA，再縮回原來的角色區。以 125% 縮放為例，350 × 288 的角色區約佔 438 × 360 個實體像素，內部渲染為 657 × 540。聊天文字沿用主視窗的螢幕密度，點擊輪廓取自最終合成畫面。[角色渲染](../apps/desktop/scripts/AvatarController.gd)

AnimationTree 混合基礎動作、上身與頭部手勢。眨眼、呼吸、視線和重心微調在本機更新，再由可用的 VRM 骨鏈驅動頭髮。按 **F3** 可試播各層、切換視線目標並查看當前狀態。[角色動作與驗收](character-motion.md)


獨立模式可搭配 `--action`、`--emotion` 預覽。Mock 模式在對話框輸入 `/action walk` 或 `/emotion confused` 可測試整條 WebSocket 路徑。一般文字會觸發思考、顯示回覆，以及說話與表情動畫。真實模式沿用既有模型與心理插件，並保留原有的記憶和送達流程。

日常使用時在聊天面板輸入文字，Angela 會用日語朗讀回覆，播放時在角色旁同步字幕與嘴型。聊天面板的「朗讀」可控制輸出。需要測試語音輸入時，以 `angela-desktop --experimental-microphone` 啟動，再按麥克風開始或結束收音。開發工具由鍵盤輸入 `/dev` 或工具選單啟動。[語音操作與測試](voice.md)

## 自主移動

正式桌寵預設啟用獨立的本機 Desktop Bridge。使用 `--no-kwin-movement` 可關閉這條通道。它用工作階段 D-Bus 載入隨安裝提供的固定 KWin 腳本，只綁定啟動器剛產生的 Godot PID、精確 app_id `org.angela.Desktop` 和該原生主視窗的內部 ID。比對不唯一時略過。Godot 經每次啟動專屬的私人目錄提出步行、接近或取消。Bridge 只接受該次 KWin D-Bus 擁有者提供的視窗和工作區尺寸。

一般散步至多 96 個邏輯像素。接近畫面目標時，Core 提供輸出名稱及該輸出內的正規化座標。Bridge 先檢查關注點及可選的矩形範圍是否有效，再用 KWin 邏輯座標在目標四邊比較停靠距離。工作區足夠時整個角色視窗與目標框約隔 18 像素，空間緊迫時縮小間距。框佔滿可用區時改保護關注點，並在回執區分兩種結果。接近路程上限是 3600 邏輯像素及 60 秒，重新命名的螢幕、不相符的工作區或沒有空間的目標會中止請求。兩種移動的每步最多 12 邏輯像素，間隔至少 120 毫秒。行走只在所在螢幕的可用工作區內進行。腳本在移動前重新核對視窗、位置和邊界，幾何或顯示器變更會終止這次行走。Godot 收到實際位移後才開始步行，從每次已確認的有向位移和時間計算身體朝向與步頻。步長依重定向後的左右腳軌跡及角色投影比例估算。轉身以髖為軸，每秒最多 155 度；左右散步各朝對應方向轉至 62 度，二維接近則隨實際路徑轉向。視窗手動拖曳、調整大小或最小化時不執行位移。關閉桌寵時，啟動器卸載腳本並清理通道。目標座標只接受配對輸出上的 0～1 範圍，且以同一角色程序、原生視窗 ID 和工作區重新核對每一步。[KWin 腳本](../services/desktop_bridge/kwin/motion.js) · [移動限制](../services/desktop_bridge/motion.py)

桌寵與後端協商 `autonomy.v1` 後，會上報目前骨架和工作階段可執行的動作。閒置經過多久都由自主服務決定是否發出請求。步行必須由 KWin 確認視窗已移動才開始播放，抵達本次目的地才回報完成。原生視窗不可辨識、桌面拒絕位移或橋接逾時時會回報不可用。拖曳、編輯中的文字輸入、對話核准或高優先級活動會中斷自主表演。兩次步行起點至少相隔 5 秒。手動拖到另一螢幕後，橋接服務改用新輸出的邏輯工作區。[KWin 腳本 API](https://develop.kde.org/docs/plasma/kwin/api/)

## 螢幕目標與觸碰

角色可轉向、蹲下查看、前傾、指向目標並轉回鏡頭。移動完成必須由 KWin 確認抵達停靠點；無法核對螢幕名稱的目標會回報不可用。專注調查、工作或背對使用者時，點擊角色會在本機觸發驚訝表情並中斷當前動作，同一次點擊仍可切換聊天框。平時的點擊與拖曳依活動和表情改用好奇、害羞或抗拒的反應。[正式角色技能](../apps/desktop/scripts/EmbodiedSkills.gd) · [雙輸出驗收](../tests/integration/test_kwin_motion.py)

下列數值來自 Godot 4.7.2、KWin 6.7.5 的私人測試工作階段，使用兩個 1240 × 810 的虛擬輸出和公開佔位角色。圖表觀察由測試提供給正式 DesktopWorld。Exploration 自行選擇目標並透過 WebSocket 發出技能；每個階段由 Godot 的回執推進。[探索規劃器](../services/perception/exploration.py) · [測試入口](../tests/integration/test_kwin_motion.py)

| 驗收 | 實測結果 |
| --- | --- |
| A．注意並接近新圖表 | 選擇圖表後先觀察，再從 (1274, 20) 走到 (1586, 148)。角色整個視窗與圖表框相隔 17.84 邏輯像素，步行朝向達 70.0°。收到 `box_kept_clear` 後，規劃器才更新位置並進入轉身階段。滿版圖表另外驗證了關注點停靠，角色已在適合位置時回報 `at_target` 和 `already_near_point`。 |
| B．背對使用者蹲下時點擊 | 輸入事件進入正式角色點擊處理器前，角色已轉過 145.0°，骨盆相對 rest 降低 0.110 個模型單位。按下及放開後讀到 `surprised` 表情、聊天框切換及 `interrupted` 回執。規劃器清除後續表演，保留該物件尚未完成調查的狀態。 |
| H．100% 與 125% 的雙輸出 | 同一視窗在兩個輸出分別向右及向左 96 邏輯像素。實際接近使用第二個輸出的邏輯尺寸 992 × 648，無法配對名稱的目標回報 `unavailable`。另一個同 app_id 的視窗保持原位。 |

以上行走以軟體渲染測得平均約 45～47 FPS。正式桌面的移動仍限定角色目前所在輸出，要去另一個輸出時先手動拖曳。角色的俯視角、眼神是否準確落在圖表細節、服裝與地面的穿模，以及不同模型的驚訝表演幅度，仍需以該模型實際觀察。

```bash
ANGELA_TEST_KWIN=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest -s tests/integration/test_kwin_motion.py tests/integration/test_autonomy_motion.py tests/security/test_desktop_motion.py
```

若已安裝本機 Qwen3-VL 權重，可從合成畫面像素重跑同一條探索與移動路徑。測試在私人虛擬 KWin 中擺放角色，另一個獨立 CPU 模型程序只分析合成圖像。圖像同時包含編輯器與圖表，兩者位置由測試程式繪製，作為最後量測的基準。[測試畫面與流程](../tests/perception/grounded_desktop_fixture.py)

```bash
ANGELA_TEST_KWIN_VISION=1 ANGELA_TEST_KWIN=1 GODOT_BIN="$PWD/.venv/bin/godot" .venv/bin/python -m pytest -s tests/integration/test_kwin_motion.py
```

本次 CPU 實測中，Qwen 正確辨認兩個物件，但直接預測的圖表和編輯器框與實際框的交並比分別只有 0.228 和 0.483。正式感知層將候選與畫面上可分辨的矩形邊界配對後，兩者交並比均為 0.988。規劃器選中了圖表，角色從 (1274, 20) 走到 (1377, 148)，整扇角色視窗距離圖表真實邊界 17.35 邏輯像素。隱私分類及辨識合計 13.77 秒，整項測試耗時 83.52 秒。畫面邊界混雜、兩個候選指向同一塊區域或配對不明時，角色保留觀察，並取消依賴精確位置的接近與指向。這組數字只描述該合成畫面。[幾何配對](../services/perception/grounding.py) · [不同佈局與位置不明的案例](../tests/perception/test_grounding.py)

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

移動測試同時建立兩個有相同固定識別的原生 Angela 視窗，兩者初始皆在 (48, 64)。KWin 回報置頂、隱藏工作列與無邊框三項均生效。測試等候 31 秒確認兩扇視窗留在原位，再發出協商後的散步請求。第一扇窗分八步走到 (144, 64)，被放上另一個輸出後收到第二個請求，往反方向走 96 像素。角色朝向分別為 +62° 與 −62°，第二扇同名視窗全程留在原位。[可重跑的整合測試](../tests/integration/test_kwin_motion.py)

真實 Core 也在獨立資料目錄接上本機 llama.cpp 的 Qwen3.5-9B，透過 WebSocket 傳送普通中文問候。模型實際生成回覆，前後收到思考、說話開始、文字、說話結束與回到閒置的事件。此模型只用於驗收，桌面沿用專案原有的模型路由。

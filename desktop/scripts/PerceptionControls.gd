extends AcceptDialog
## Only an explicit button press requests a portal session. No frames enter Godot.
var _client
var _bubble: Control
var _open := Button.new()
var _indicator := Button.new()
var _source := OptionButton.new()
var _coords: Array[SpinBox] = []
var _excluded := LineEdit.new()
var _state := Label.new()
var _scope := Label.new()
var _message := Label.new()
var _start := Button.new()
var _pause := Button.new()
var _revoke := Button.new()
var _last_request := {}
var _active := false
var _app_id_format := RegEx.create_from_string("^[a-zA-Z0-9_.*:-]{1,128}$")


func attach(main: Control, client) -> void:
	_client = client
	_bubble = main.get_node("ChatBubble")
	title = "螢幕感知"
	get_ok_button().text = "關閉"
	var body := VBoxContainer.new()
	add_child(body)
	for label in [_state, _scope, _message]:
		label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
		label.custom_minimum_size.x = 260
	_state.text = "尚未取得狀態"
	body.add_child(_state)
	body.add_child(_scope)
	_source.add_item("由系統選擇視窗")
	_source.set_item_metadata(0, "window")
	_source.add_item("由系統選擇螢幕")
	_source.set_item_metadata(1, "monitor")
	body.add_child(_source)
	var bounds := Label.new()
	bounds.text = "觀察範圍（授權畫面的百分比）"
	body.add_child(bounds)
	var grid := GridContainer.new()
	grid.columns = 4
	body.add_child(grid)
	for i in 4:
		var label := Label.new()
		label.text = ["左", "上", "右", "下"][i]
		grid.add_child(label)
		var number := SpinBox.new()
		number.accessibility_name = label.text
		number.max_value = 100
		number.step = 0.1
		number.value = 0 if i < 2 else 100
		grid.add_child(number)
		_coords.append(number)
	var excluded_title := Label.new()
	excluded_title.text = "排除應用程式 ID（用逗號分隔）"
	body.add_child(excluded_title)
	_excluded.placeholder_text = "org.example.Private"
	_excluded.tooltip_text = "可用 * 比對多個應用程式，例如 org.example.*"
	_excluded.max_length = 4160
	body.add_child(_excluded)
	var actions := HBoxContainer.new()
	body.add_child(actions)
	for entry in [[_start,"開始","start"],[_pause,"暫停","pause"],[_revoke,"撤銷","revoke"]]:
		var button: Button = entry[0]
		button.text = entry[1]
		button.pressed.connect(_request.bind(entry[2]))
		actions.add_child(button)
	body.add_child(_message)
	_open.text = "感知"
	_open.disabled = true
	_open.tooltip_text = "螢幕感知範圍與授權"
	main.get_node("ChatBubble/Layout/Header").add_child(_open)
	main.get_node("ChatBubble/Layout/Header").move_child(_open, -2)
	_open.pressed.connect(_display)
	_indicator.text = "螢幕感知中"
	_indicator.tooltip_text = "查看感知範圍、暫停或撤銷"
	_indicator.visible = false
	_indicator.size_flags_horizontal = Control.SIZE_SHRINK_CENTER
	main.get_node("StatusDock").add_child(_indicator)
	_indicator.pressed.connect(_display)
	_bubble.visibility_changed.connect(_indicator_state)
	client.received.connect(_event)
	client.availability_changed.connect(_connection)


func _display() -> void:
	_message.text = ""
	popup_centered(Vector2i(316, 359))


func _indicator_state() -> void:
	_indicator.visible = _active and not _bubble.visible


func _connection(connected: bool) -> void:
	if not connected:
		_active = false
		_open.disabled = true
		_state.text = "已斷線"
		_open.text = "感知"
		_scope.text = ""
		_last_request.clear()
		_indicator_state()
		hide()


func _event(kind: String, data: Dictionary) -> void:
	if kind != "autonomy.perception.status" or not _client.autonomy_available:
		return
	_open.disabled = false
	var state: String = data.get("state", "")
	_active = state in ["active", "requesting"]
	var caption: String = {"off":"未啟用", "revoked":"已撤銷", "locked":"已鎖定，感知暫停",
		"paused":"已暫停", "requesting":"正在請求授權", "active":"正在觀察",
		"unavailable":"無法感知", "denied":"授權已拒絕"}.get(state,state)
	_state.text = caption
	_message.text = ""
	if not str(data.get("detail","")).is_empty():
		_state.text += "\n" + str(data.detail).left(256)
	_open.text = "感知中" if state == "active" else "感知"
	_indicator.text = caption
	_indicator_state()
	if state in ["off","revoked"]:
		_last_request.clear()
		_scope.text = ""
	if data.get("scope") is Dictionary:
		_restore_scope(data.scope)


func _restore_scope(scope: Dictionary) -> void:
	var source = scope.get("source")
	var region = scope.get("region")
	var excluded = scope.get("excluded_apps")
	if source not in ["window", "monitor"] or not region is Array or region.size() != 4:
		return
	for n in region:
		if not (n is int or n is float) or not is_finite(n) or n < 0 or n > 1:
			return
	if region[2] <= 0 or region[3] <= 0 or region[0] + region[2] > 1.0000001 or region[1] + region[3] > 1.0000001:
		return
	if not excluded is Array or excluded.size() > 32:
		return
	for id in excluded:
		if not id is String or not _app_id_format.search(id):
			return
	var edges := [region[0], region[1], region[0] + region[2], region[1] + region[3]]
	for i in 4:
		_coords[i].value = 100.0 * edges[i]
	_source.select(0 if source == "window" else 1)
	_excluded.text = ", ".join(excluded)
	_last_request = {"source":source, "region":region.duplicate(), "excluded_apps":excluded.duplicate()}
	_describe_scope(source, excluded)


func _describe_scope(source: String, excluded: Array) -> void:
	_scope.text = "%s範圍　%.1f%%, %.1f%% – %.1f%%, %.1f%%\n排除　%s" % [
		"視窗" if source == "window" else "螢幕", _coords[0].value, _coords[1].value,
		_coords[2].value, _coords[3].value, "、".join(excluded) if not excluded.is_empty() else "無"]


func _region_from_edges(values: Array) -> Array:
	if _last_request.has("region"):
		var saved: Array = _last_request.region
		var edges := [saved[0], saved[1], saved[0] + saved[2], saved[1] + saved[3]]
		var same := true
		for i in 4:
			same = same and is_equal_approx(_coords[i].value, snappedf(edges[i] * 100, _coords[i].step))
		if same:
			return saved.duplicate()
	return [values[0], values[1], values[2] - values[0], values[3] - values[1]]


func _request(operation: String) -> void:
	var values := []
	for coord in _coords:
		values.append(coord.value / 100.0)
	var excluded := []
	for part in _excluded.text.split(",", false):
		var id := part.strip_edges()
		if not id.is_empty() and id not in excluded:
			excluded.append(id)
	var payload := {"operation":operation, "source":_source.get_selected_metadata(), "region":values, "excluded_apps":excluded}
	if operation == "start":
		payload.region = _region_from_edges(values)
		if payload.region[2] <= 0 or payload.region[3] <= 0:
			_message.text = "右、下邊界必須分別大於左、上邊界。"
			return
		for id: String in excluded:
			if not _app_id_format.search(id):
				_message.text = "請輸入應用程式 ID 或含 * 的比對字串。"
				return
		if excluded.size() > 32:
			_message.text = "最多可指定 32 個排除項目。"
			return
		if payload.source == "monitor" and not excluded.is_empty():
			_message.text = "螢幕可能包含被排除的視窗。請改選單一視窗。"
			return
	else:
		# Invalid edits must never block stopping or revoking the last request.
		payload = _last_request.duplicate(true) if not _last_request.is_empty() else {
			"source":"window","region":[0.0,0.0,1.0,1.0],"excluded_apps":[]}
		payload.operation = operation
	if _client.send_event("autonomy.perception.configure", payload):
		if operation == "start":
			_last_request = payload.duplicate(true)
			_describe_scope(payload.source, excluded)
		_message.text = "等待感知服務回覆…"
	else:
		_message.text = "服務連線中斷，請查看感知狀態。"

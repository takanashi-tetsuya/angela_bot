extends ConfirmationDialog
## The Core owns persisted settings. This UI reports only Angela's own interactions.
var _client
var _voice
var _main
var _open := Button.new()
var _fields := {}
var _settings := {}
var _presence := {}
var _error := Label.new()
var _speech_status := Label.new()
var _status_refresh := Timer.new()
var _dragging := false
var _pending_chat := false

const SPEECH_REASONS := {
	"ready":"關閉設定後，有合適話題時可以主動發言。",
	"disabled":"主動發言已停用。自主模式已關閉。",
	"busy":"主動發言暫停，正在忙碌或互動中。",
	"silent":"主動發言暫停，自主活動設為靜音。",
	"audio_disabled":"主動發言暫停，桌寵朗讀已關閉。",
	"system_dnd":"主動發言暫停，KDE 免打擾已開啟。",
	"dnd_unknown":"主動發言暫停，暫時無法確認 KDE 免打擾狀態。",
	"quiet_hours":"主動發言暫停，目前是安靜時段。",
	"cooldown":"距離上次主動發言尚未達到最短間隔。",
	"reserved":"目前已有一句主動發言正在準備。",
}


func attach(main: Control, client, voice) -> void:
	_main = main
	_client = client
	_voice = voice
	title = "自主模式"
	dialog_hide_on_ok = false
	get_ok_button().text = "套用"
	get_cancel_button().text = "取消"
	var body := VBoxContainer.new()
	add_child(body)
	for key in ["enabled", "silent", "busy", "quiet_enabled", "remember_screen_activity"]:
		var check := CheckBox.new()
		check.text = {"enabled":"啟用自主模式", "silent":"自主活動保持安靜", "busy":"忙碌中，暫停自主活動",
				"quiet_enabled":"啟用安靜時段", "remember_screen_activity":"在本機記住反覆觀察到的活動"}[key]
		if key == "remember_screen_activity":
			check.tooltip_text = "只記時間、活動類別和觀察依據。關閉後停止新增，仍可詢問先前的記憶。"
		body.add_child(check)
		_fields[key] = check
	for key in ["quiet_start", "quiet_end", "speech_interval_minutes", "daily_llm_budget"]:
		var row := HBoxContainer.new()
		body.add_child(row)
		var label := Label.new()
		label.text = {"quiet_start":"安靜開始", "quiet_end":"安靜結束", "speech_interval_minutes":"發言最短間隔（分）",
				"daily_llm_budget":"每日模型呼叫上限"}[key]
		label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		row.add_child(label)
		if key.begins_with("quiet_"):
			var clock := LineEdit.new()
			clock.max_length = 5
			clock.placeholder_text = "HH:MM"
			clock.tooltip_text = "本地時間。開始與結束相同時，全天保持安靜。"
			clock.custom_minimum_size.x = 90
			row.add_child(clock)
			_fields[key] = clock
		else:
			var quantity := SpinBox.new()
			quantity.min_value = 5 if key == "speech_interval_minutes" else 0
			quantity.max_value = 1440 if key == "speech_interval_minutes" else 24
			row.add_child(quantity)
			_fields[key] = quantity
	_speech_status.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_speech_status.hide()
	body.add_child(_speech_status)
	body.add_child(_error)
	_status_refresh.wait_time = 10.0
	add_child(_status_refresh)
	_status_refresh.timeout.connect(_request_speech_status)
	_open.text = "自主"
	_open.tooltip_text = "自主活動與發言設定"
	_open.disabled = true
	voice.add_child(_open)
	_open.pressed.connect(_edit)
	confirmed.connect(_save)
	visibility_changed.connect(_sync_presence)
	visibility_changed.connect(_status_visibility_changed)
	client.received.connect(_event)
	client.availability_changed.connect(_connection)
	voice.status_changed.connect(_sync_presence)
	main.get_node("ChatBubble/Layout/Composer/Input").text_changed.connect(func(_text): _sync_presence())
	for path in ["ChatBubble", "ToolArguments", "ApprovalDialog", "MotionDebugPanel"]:
		main.get_node(path).visibility_changed.connect(_sync_presence)
	var handle = main.get_node("DragHandle")
	if handle.has_signal("dragging_changed"):
		handle.dragging_changed.connect(func(value): _dragging = value; _sync_presence())


func _edit() -> void:
	for key in _fields:
		var field = _fields[key]
		if not _settings.has(key):
			field.hide()
			continue
		field.show()
		if field is CheckBox:
			field.set_pressed_no_signal(_settings[key])
		elif field is LineEdit:
			var minute := int(_settings[key])
			field.text = "%02d:%02d" % [minute / 60, minute % 60]
		else:
			field.value = _settings[key]
	_error.text = ""
	popup_centered(Vector2i(305, 420))


func _status_visibility_changed() -> void:
	_speech_status.visible = visible and _client.speech_status_available
	if _speech_status.visible:
		_speech_status.text = "正在確認主動發言狀態…"
		_request_speech_status()
		_status_refresh.start()
	else:
		_status_refresh.stop()


func _request_speech_status() -> void:
	_client.send_event("autonomy.speech.status.request", {"other_interaction":_other_interaction()})


func _minutes(clock: String) -> int:
	var parts := clock.split(":")
	if parts.size() != 2 or parts[0].length() not in [1, 2] or parts[1].length() != 2:
		return -1
	for character in clock:
		if character not in "0123456789:":
			return -1
	var hour := parts[0].to_int()
	var minute := parts[1].to_int()
	return hour * 60 + minute if hour < 24 and minute < 60 else -1


func _save() -> void:
	var values := {}
	for key in _fields:
		if not _settings.has(key):
			continue
		var field = _fields[key]
		if field is CheckBox:
			values[key] = field.button_pressed
		elif field is LineEdit:
			var minute := _minutes(field.text)
			if minute < 0:
				_error.text = "請輸入 00:00 至 23:59 的時間。"
				return
			values[key] = minute
		else:
			values[key] = int(field.value)
	if _client.send_event("autonomy.configure", values):
		hide()


func _connection(available: bool) -> void:
	if not available:
		_settings.clear()
		_presence.clear()
		_open.disabled = true
		_pending_chat = false
		hide()


func _event(kind: String, data: Dictionary) -> void:
	if not _client.autonomy_available:
		return
	match kind:
		"autonomy.settings":
			_settings = data.duplicate()
			_open.disabled = false
			_sync_presence()
		"autonomy.speech.status":
			if visible and _client.speech_status_available:
				_speech_status.text = SPEECH_REASONS.get(data.get("reason"), "暫時無法確認主動發言狀態。")
		"autonomy.speech":
			_sync_presence()
			_voice.offer_autonomous(data.id, int(data.epoch), _presence.get("audio_allowed", false) and not _presence.get("busy", true))
		"autonomy.cancel":
			if _voice.autonomous_id == data.id:
				_voice.interrupt_autonomous()
		"avatar.state":
			_pending_chat = data.get("state", "idle") != "idle"
			_sync_presence()
		"error":
			_pending_chat = false
			_sync_presence()


func typed_message(text: String) -> void:
	# Some slash commands respond directly without emitting a chat lifecycle.
	_pending_chat = not text.begins_with("/")
	_voice.interrupt_autonomous()
	_sync_presence()


func _other_interaction() -> bool:
	var busy: bool = _main._shared_board.visible or _main._perception_controls.visible or _dragging or _pending_chat or not _main.get_node("ChatBubble/Layout/Composer/Input").text.is_empty()
	for path in ["ToolArguments", "ApprovalDialog", "MotionDebugPanel"]:
		busy = busy or _main.get_node(path).visible
	return busy or _voice.occupied_by_conversation()


func _sync_presence() -> void:
	if _settings.is_empty() or not _client.authenticated:
		return
	var busy: bool = visible or _main.get_node("ChatBubble").visible or _settings.busy or _other_interaction()
	var allow_audio: bool = _settings.enabled and not _settings.silent and _voice.permits_autonomous_audio()
	var updated := {"busy":busy, "audio_allowed":allow_audio}
	if updated != _presence:
		_presence = updated
		if busy or not allow_audio:
			_voice.interrupt_autonomous()
		_client.send_event("autonomy.presence", updated)

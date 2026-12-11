extends HBoxContainer
## Shared output path for typed replies and autonomous Japanese speech.

signal feedback(message: String)
signal status_changed

const PREFERENCES := "user://voice.cfg"
const MICROPHONE_SETTING := "angela/experimental/microphone"

var microphone_enabled := false
var connected := false
var status := ""
var _client
var _avatar
var _epoch := 0
var _awaiting := false
var _read_preference := true
var autonomous_id := ""
var _ignore_cancelled_audio := false
var _audible_performance := false


static func input_experiment_enabled() -> bool:
	return (ProjectSettings.get_setting(MICROPHONE_SETTING, false) == true
			and ProjectSettings.get_setting("audio/driver/enable_input", false) == true)


func setup(client, avatar) -> void:
	_client = client
	_avatar = avatar
	var settings := ConfigFile.new()
	if settings.load(PREFERENCES) == OK:
		_read_preference = settings.get_value("voice", "read_aloud", true) == true
	$Playback.attach(avatar)
	client.received.connect(_on_event)
	client.availability_changed.connect(_available)
	$Playback.drained.connect(_drained)
	$Playback.caption_changed.connect(_on_caption)
	$Playback.segment_started.connect(_segment_started)
	$Playback.invalid_audio.connect(func(): _voice_error("收到無效音訊，已停止播放。"))
	$Read.toggled.connect(_read_toggled)
	_available(client.authenticated)


func _segment_started(segment: int) -> void:
	if segment > 0 and connected:
		_client.send_event("voice.playback.started", {"epoch":_epoch, "segment":segment})


func _on_caption(text: String) -> void:
	if text.is_empty():
		return
	if not autonomous_id.is_empty() and not _audible_performance:
		_audible_performance = true
		_client.send_event("autonomy.result", {"id":autonomous_id, "status":"started"})
	_set_status("說話")


func _available(value: bool) -> void:
	connected = value
	if not value:
		_clear_reply()
		_epoch = 0
	_refresh_controls()
	if value:
		_configure()


func _idle_status() -> String:
	return ""


func _refresh_controls() -> void:
	$Read.disabled = not connected or microphone_enabled
	$Read.set_pressed_no_signal(_read_preference or microphone_enabled)
	_avatar.voiced_gestures = connected and $Read.button_pressed
	status_changed.emit()


func _configure() -> void:
	_ignore_cancelled_audio = false
	_epoch += 1
	_client.send_event("voice.configure", {"epoch": _epoch, "enabled": $Read.button_pressed, "stream":true})


func _clear_reply() -> void:
	_finish_autonomous("interrupted")
	_awaiting = false
	$Playback.stop()
	_set_status("")


func _set_status(value: String) -> void:
	status = value
	status_changed.emit()


func _read_toggled(enabled: bool) -> void:
	_read_preference = enabled
	var settings := ConfigFile.new()
	settings.set_value("voice", "read_aloud", enabled)
	if settings.save(PREFERENCES) != OK:
		push_warning("無法儲存朗讀偏好，本次連線仍套用選擇。")
	_clear_reply()
	_refresh_controls()
	_configure()


func _voice_error(message: String) -> void:
	_finish_autonomous("failed")
	_clear_reply()
	_set_status(_idle_status())
	feedback.emit(message)


func _drained() -> void:
	_finish_autonomous("completed" if _audible_performance else "failed")
	_awaiting = false
	_set_status(_idle_status())


func permits_autonomous_audio() -> bool:
	return connected and _read_preference and $Read.button_pressed


func occupied_by_conversation() -> bool:
	return autonomous_id.is_empty() and (_awaiting or $Playback.busy())


func interrupt_autonomous() -> void:
	if autonomous_id.is_empty():
		return
	_finish_autonomous("interrupted")
	$Playback.stop()
	_set_status(_idle_status())


func _finish_autonomous(outcome: String) -> void:
	if autonomous_id.is_empty():
		return
	var id := autonomous_id
	autonomous_id = ""
	_audible_performance = false
	_ignore_cancelled_audio = outcome != "completed"
	if connected:
		_client.send_event("autonomy.result", {"id":id, "status":outcome})


func offer_autonomous(id: String, epoch: int, allowed: bool) -> void:
	if id == autonomous_id:
		return
	if epoch != _epoch or not allowed or not permits_autonomous_audio() or occupied_by_conversation() or not autonomous_id.is_empty():
		_client.send_event("autonomy.result", {"id":id, "status":"unavailable"})
		if epoch == _epoch and autonomous_id.is_empty():
			_ignore_cancelled_audio = true
		return
	_ignore_cancelled_audio = false
	_audible_performance = false
	autonomous_id = id


func _on_event(kind: String, data: Dictionary) -> void:
	if not $Read.button_pressed or not connected:
		return
	if kind == "speech.start":
		if not $Playback.busy():
			_avatar.set_voice_pending()
		return
	if kind == "speech.end" and _awaiting:
		if not $Playback.busy():
			_set_status("合成")
		return
	if kind == "error" and _awaiting:
		_voice_error(data.get("message", "語音回覆未完成。"))
		return
	if int(data.get("epoch", -1)) != _epoch:
		return
	if kind == "voice.playback.reset":
		interrupt_autonomous()
		_ignore_cancelled_audio = false
	elif _ignore_cancelled_audio and (kind.begins_with("voice.playback.") or kind == "voice.error"):
		return
	match kind:
		"voice.playback.reset":
			$Playback.stop()
			_set_status("思考")
			_awaiting = true
		"voice.playback.begin":
			if not $Playback.busy():
				_set_status("接收")
			$Playback.begin(data)
		"voice.playback.chunk":
			var received: int = $Playback.append(data)
			if received >= 0:
				_client.send_event("voice.playback.ack", {"epoch": _epoch, "offset": received})
		"voice.playback.end":
			$Playback.finish_segment()
		"voice.playback.done":
			if data.get("truncated", false):
				feedback.emit("語音已達長度上限，完整回覆請見文字。")
			$Playback.all_received()
		"voice.error":
			_voice_error(data.message)

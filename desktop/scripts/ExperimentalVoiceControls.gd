extends "res://scripts/VoiceControls.gd"
## Opt-in hands-free input. Playback and its protocol are owned by VoiceControls.

signal transcribed(text: String)
signal provisional_transcript(text: String)
signal reply_ready(text: String)

const LANGUAGES := ["zh", "ja", "auto"]

var quiet := false
var input_available: bool:
	get:
		return connected and _live_feedback
var _offset := 0
var _live_feedback := false
var _awaiting_first_clause := false


func setup(client, avatar) -> void:
	$Language.add_item("中文輸入")
	$Language.add_item("日語輸入")
	$Language.add_item("自動辨識")
	$Capture.route_playback($Playback)
	$Capture.chunk_ready.connect(_upload)
	$Capture.speech_started.connect(_start_utterance)
	$Capture.ended.connect(_end_utterance)
	$Capture.device_failed.connect(func(): _input_failed("收不到麥克風資料，請檢查 KDE 音訊輸入裝置和權限。"))
	$Capture.duration_limit.connect(func(): feedback.emit("已送出五分鐘的發言，請停頓後再繼續。"))
	$Capture.quiet_changed.connect(_quiet_changed)
	super(client, avatar)


func _segment_started(segment: int) -> void:
	if segment == 0 and _live_feedback and microphone_enabled and autonomous_id.is_empty():
		_client.send_event("voice.playback.started", {"epoch":_epoch})
	super(segment)


func _available(value: bool) -> void:
	var was_listening := microphone_enabled
	if not value:
		_live_feedback = false
		microphone_enabled = false
		$Capture.stop()
	super(value)
	if was_listening and not value:
		feedback.emit("Angela 語音服務已斷線，麥克風已關閉。")


func _refresh_controls() -> void:
	$Language.disabled = not input_available or microphone_enabled
	super()


func _clear_reply() -> void:
	_awaiting_first_clause = false
	quiet = false
	$Partial.text = ""
	super()


func _idle_status() -> String:
	return "聆聽" if microphone_enabled else ""


func occupied_by_conversation() -> bool:
	return (microphone_enabled and $Capture.active and not $Capture.watching) or super()


func _quiet_changed(value: bool) -> void:
	quiet = value
	status_changed.emit()


func set_microphone_enabled(enabled: bool, source: AudioStream = null) -> void:
	if enabled == microphone_enabled:
		return
	if enabled and not input_available:
		feedback.emit("實驗性麥克風需連接已啟用語音輸入的 Angela Core。")
		return
	if enabled and not $Capture.start(source):
		_input_failed("無法開啟麥克風，請檢查 KDE 音訊輸入裝置與麥克風權限。")
		return
	# Opening the microphone during a spoken reply should let that reply
	# continue until the user actually speaks.
	var keep_playing: bool = enabled and $Read.button_pressed
	microphone_enabled = enabled
	if not enabled:
		$Capture.stop()
	if not keep_playing:
		_clear_reply()
	_refresh_controls()
	if connected and not keep_playing:
		_configure()
	if connected and _live_feedback:
		_client.send_event("voice.microphone", {"epoch":_epoch, "enabled":enabled})
	if enabled and not _awaiting and not $Playback.busy():
		_set_status("聆聽")


func _start_utterance() -> void:
	# Local cutoff does not wait for a round trip or the first ASR hypothesis.
	_finish_autonomous("interrupted")
	_ignore_cancelled_audio = false
	$Playback.stop()
	_epoch += 1
	_offset = 0
	_awaiting = false
	_awaiting_first_clause = false
	$Partial.text = ""
	if not _client.send_event("voice.capture.begin", {"epoch": _epoch,
			"language":LANGUAGES[$Language.selected], "stream":true}):
		_input_failed("未連接語音服務。")
		return
	_set_status("在聽")


func _upload(bytes: PackedByteArray) -> void:
	if _client.send_event("voice.capture.chunk", {"epoch": _epoch, "offset": _offset,
			"data": Marshalls.raw_to_base64(bytes)}):
		_offset += bytes.size()
	else:
		_input_failed("麥克風資料未能傳送，請重試。")


func _end_utterance() -> void:
	_awaiting = true
	_set_status("辨識")
	if not _client.send_event("voice.capture.end", {"epoch": _epoch}):
		_input_failed("未連接語音服務。")


func _input_failed(message: String) -> void:
	set_microphone_enabled(false)
	_refresh_controls()
	feedback.emit(message)


func _on_event(kind: String, data: Dictionary) -> void:
	if kind == "voice.live.supported" and connected and data.is_empty():
		_live_feedback = true
		_refresh_controls()
		return
	if microphone_enabled and connected and $Read.button_pressed:
		if kind == "chat.reply" and _awaiting_first_clause:
			var reply: String = data.get("text", "").strip_edges()
			if not reply.is_empty():
				_awaiting_first_clause = false
				reply_ready.emit(reply)
		if int(data.get("epoch", -1)) == _epoch:
			match kind:
				"voice.transcript.partial":
					$Partial.text = data.text
					provisional_transcript.emit(data.text)
				"voice.transcript":
					$Partial.text = ""
					_awaiting_first_clause = true
					_set_status("思考")
					transcribed.emit(data.text)
				"voice.playback.reset":
					if not $Capture.watching:
						$Capture.listen_again()
				"voice.playback.done":
					$Partial.text = ""
	super(kind, data)

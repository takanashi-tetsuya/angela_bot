extends HBoxContainer

signal transcribed(text: String)
signal feedback(message: String)
signal status_changed

var _client
var _avatar
var _epoch := 0
var _offset := 0
var _awaiting := false
var _language := "ja"
var _restore_read := false
var status := ""
var quiet := false


func setup(client, avatar) -> void:
	_client = client
	_avatar = avatar
	$Playback.attach(avatar)
	client.received.connect(_on_event)
	client.availability_changed.connect(_available)
	$Capture.chunk_ready.connect(_upload)
	$Capture.speech_started.connect(_start_utterance)
	$Capture.ended.connect(_end_recording)
	$Capture.device_failed.connect(func(): _fail("收不到麥克風資料，請檢查 KDE 音訊輸入裝置和權限。"))
	$Capture.quiet_changed.connect(_quiet_changed)
	$Playback.drained.connect(_drained)
	$Playback.invalid_audio.connect(func(): _fail("收到無效音訊，已停止播放。"))
	$Record.pressed.connect(_record_button)
	$Read.toggled.connect(_read_toggled)
	$HandsFree.toggled.connect(set_continuous)
	_available(client.authenticated)


func _available(value: bool) -> void:
	$Read.disabled = not value
	$HandsFree.disabled = not value
	$Record.disabled = not value
	if not value:
		_avatar.voiced_gestures = false
		var was_listening: bool = $Capture.active
		$Read.set_pressed_no_signal(false)
		$HandsFree.set_pressed_no_signal(false)
		_reset()
		_epoch = 0
		if was_listening:
			feedback.emit("Angela 語音服務已斷線，麥克風已關閉。")
	status_changed.emit()


func _set_status(value: String, record_caption: String) -> void:
	status = value
	$Record.text = record_caption
	status_changed.emit()


func _quiet_changed(value: bool) -> void:
	quiet = value
	status_changed.emit()


func _reset() -> void:
	_awaiting = false
	quiet = false
	$Capture.stop()
	$Playback.stop()
	_set_status("", "日語錄音")


func _read_toggled(enabled: bool) -> void:
	_avatar.voiced_gestures = enabled
	_epoch += 1
	if not enabled:
		$HandsFree.set_pressed_no_signal(false)
	_reset()
	_client.send_event("voice.configure", {"epoch": _epoch, "enabled": enabled})


func set_continuous(enabled: bool, language := "ja") -> void:
	$HandsFree.set_pressed_no_signal(enabled)
	if enabled:
		_language = language
		_restore_read = $Read.button_pressed
		$Read.set_pressed_no_signal(true)
		_read_toggled(true)
		_listen()
	else:
		$Read.set_pressed_no_signal(_restore_read)
		_read_toggled(_restore_read)


func _listen() -> void:
	# Keep only a short, local pre-roll while waiting. An utterance begins on speech.
	if not $Capture.active:
		quiet = false
	if not $Capture.start(null, true):
		_fail("無法開啟麥克風，請檢查 KDE 音訊輸入裝置與麥克風權限。")
		return
	_set_status("聆聽", "開始錄音")


func _record_button() -> void:
	if $Capture.active and not $Capture.watching:
		$Capture.finish()
	else:
		if not $HandsFree.button_pressed:
			_language = "ja"
		_start()


func _start(source: AudioStream = null) -> void:
	_reset()
	$Read.set_pressed_no_signal(true)
	if not $Capture.start(source):
		_fail("無法開啟麥克風，請檢查 KDE 音訊輸入裝置與麥克風權限。")
		return
	_start_utterance()


func _start_utterance() -> void:
	_avatar.voiced_gestures = true
	# Keep the capture pre-roll when speech interrupts an earlier reply.
	$Playback.stop()
	_epoch += 1
	_offset = 0
	_awaiting = false
	if not _client.send_event("voice.capture.begin", {"epoch": _epoch, "language": _language}):
		_fail("未連接語音服務。")
		return
	_set_status("收音", "收音中 · 送出")


func _upload(bytes: PackedByteArray) -> void:
	if _client.send_event("voice.capture.chunk", {"epoch": _epoch, "offset": _offset,
			"data": Marshalls.raw_to_base64(bytes)}):
		_offset += bytes.size()
	else:
		_fail("麥克風資料未能傳送，請重試。")


func _end_recording(has_voice: bool) -> void:
	if not has_voice:
		_fail("未偵測到語音，請檢查系統麥克風靜音或輸入裝置。")
		return
	_awaiting = true
	_set_status("辨識", "辨識中 · 打斷")
	if not _client.send_event("voice.capture.end", {"epoch": _epoch}):
		_fail("未連接語音服務。")
	elif $HandsFree.button_pressed and not $Capture.start(null, true):
		_fail("無法重新開啟麥克風，請檢查輸入裝置。")


func _fail(message: String) -> void:
	var read_after_error: bool = _restore_read if $HandsFree.button_pressed else $Read.button_pressed
	$HandsFree.set_pressed_no_signal(false)
	$Read.set_pressed_no_signal(read_after_error)
	_read_toggled(read_after_error)
	feedback.emit(message)


func _drained() -> void:
	_awaiting = false
	if $HandsFree.button_pressed and _client.authenticated:
		_listen()
	else:
		_set_status("", "日語錄音")


func _on_event(kind: String, data: Dictionary) -> void:
	if not $Read.button_pressed:
		return
	if kind == "speech.start":
		_avatar.set_voice_pending()
		return
	if kind == "speech.end" and _awaiting:
		_set_status("合成", "產生語音中 · 打斷")
		return
	if kind == "error" and _awaiting:
		_fail(data.get("message", "語音回覆未完成。"))
		return
	if int(data.get("epoch", -1)) != _epoch:
		return
	match kind:
		"voice.transcript":
			_set_status("思考", "思考中 · 打斷")
			transcribed.emit(data.text)
		"voice.playback.reset":
			$Playback.stop()
			if $Capture.active and not $Capture.watching:
				$Capture.stop()
				if $HandsFree.button_pressed and not $Capture.start(null, true):
					_fail("無法重新開啟麥克風，請檢查輸入裝置。")
					return
			_set_status("思考", "思考中 · 打斷")
			_awaiting = true
		"voice.playback.begin":
			$Playback.begin(data)
			_set_status("說話", "朗讀中 · 打斷")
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
			_fail(data.message)

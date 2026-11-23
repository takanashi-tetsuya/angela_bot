extends HBoxContainer

signal transcribed(text: String)
signal feedback(message: String)

var _client
var _avatar
var _epoch := 0
var _offset := 0
var _awaiting := false


func setup(client, avatar) -> void:
	_client = client
	_avatar = avatar
	$Playback.attach(avatar)
	client.received.connect(_on_event)
	client.availability_changed.connect(_available)
	$Capture.chunk_ready.connect(_upload)
	$Capture.voice_interrupted.connect(_barge_in)
	$Capture.ended.connect(_end_recording)
	$Playback.drained.connect(_drained)
	$Playback.invalid_audio.connect(func(): _fail("收到無效音訊，已停止播放。"))
	$Record.pressed.connect(_record_button)
	$Read.toggled.connect(_read_toggled)
	$HandsFree.toggled.connect(_continuous)
	_available(client.authenticated)


func _available(value: bool) -> void:
	$Read.disabled = not value
	$HandsFree.disabled = not value
	$Record.disabled = not value
	if not value:
		_reset()
		$Read.set_pressed_no_signal(false)
		$HandsFree.set_pressed_no_signal(false)
		_epoch = 0


func _reset() -> void:
	_awaiting = false
	$Capture.stop()
	$Playback.stop()
	$Record.text = "日語錄音"


func _read_toggled(enabled: bool) -> void:
	_epoch += 1
	_reset()
	if not enabled:
		$HandsFree.set_pressed_no_signal(false)
	_client.send_event("voice.configure", {"epoch": _epoch, "enabled": enabled})


func _continuous(enabled: bool) -> void:
	if enabled:
		_start()
	else:
		_read_toggled($Read.button_pressed)


func _record_button() -> void:
	if $Capture.active and not $Capture.watching:
		$Capture.finish()
	else:
		_start()


func _start(source: AudioStream = null) -> void:
	_reset()
	_epoch += 1
	_offset = 0
	$Read.set_pressed_no_signal(true)
	if not _client.send_event("voice.capture.begin", {"epoch": _epoch}):
		_fail("未連接語音服務。")
		return
	if not $Capture.start(source):
		_fail("無法開啟麥克風，請檢查輸入裝置。")
		return
	$Record.text = "聆聽中 · 送出"


func _barge_in() -> void:
	# Stop local playback immediately, retaining the recorder's pre-roll for the new turn.
	$Playback.stop()
	_epoch += 1
	_offset = 0
	_awaiting = false
	if not _client.send_event("voice.capture.begin", {"epoch": _epoch}):
		_fail("未連接語音服務。")
		return
	$Record.text = "聆聽中 · 送出"


func _upload(bytes: PackedByteArray) -> void:
	if _client.send_event("voice.capture.chunk", {"epoch": _epoch, "offset": _offset,
			"data": Marshalls.raw_to_base64(bytes)}):
		_offset += bytes.size()
	else:
		_fail("麥克風資料未能傳送，請重試。")


func _end_recording(has_voice: bool) -> void:
	if not has_voice:
		_fail("未偵測到語音，請檢查輸入或再試一次。")
		return
	_awaiting = true
	$Record.text = "辨識中 · 打斷"
	_client.send_event("voice.capture.end", {"epoch": _epoch})
	if $HandsFree.button_pressed:
		$Capture.start(null, true)


func _fail(message: String) -> void:
	$HandsFree.set_pressed_no_signal(false)
	_read_toggled($Read.button_pressed)
	feedback.emit(message)


func _drained() -> void:
	_awaiting = false
	$Record.text = "日語錄音"
	if $HandsFree.button_pressed and _client.authenticated:
		_start()


func _on_event(kind: String, data: Dictionary) -> void:
	if not $Read.button_pressed:
		return
	if kind == "speech.start":
		_avatar.set_voice_pending()
		return
	if kind == "error" and _awaiting:
		_fail(data.get("message", "語音回覆未完成。"))
		return
	if int(data.get("epoch", -1)) != _epoch:
		return
	match kind:
		"voice.transcript":
			$Record.text = "思考中 · 打斷"
			transcribed.emit(data.text)
		"voice.playback.reset":
			$Playback.stop()
			# A typed turn can replace a partially recorded utterance.
			if $Capture.active and not $Capture.watching:
				$Capture.stop()
				if $HandsFree.button_pressed:
					$Capture.start(null, true)
			$Record.text = "思考中 · 打斷"
			_awaiting = true
		"voice.playback.begin":
			$Playback.begin(data)
			$Record.text = "朗讀中 · 打斷"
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

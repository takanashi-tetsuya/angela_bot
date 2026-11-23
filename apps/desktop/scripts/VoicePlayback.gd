extends Node
## Queue PCM segments, then drive the avatar from the device's audible playback time.

signal drained
signal invalid_audio
const SpeechPerformance = preload("res://scripts/motion/SpeechPerformance.gd")
var _player := AudioStreamPlayer.new()
var _avatar
var _queue: Array[Dictionary] = []
var _incoming := {}
var _current := {}
var _buffered := 0
var _complete := false
var _latency := 0.0
var _previous_position := 0.0


func _ready() -> void:
	add_child(_player)
	_player.finished.connect(_next)
	set_process(false)


func attach(avatar) -> void:
	_avatar = avatar


func busy() -> bool:
	return not _current.is_empty() or not _queue.is_empty() or not _incoming.is_empty()


func begin(data: Dictionary) -> void:
	var length := int(data.get("length", 0))
	var rate := int(data.get("rate", 0))
	if (not _incoming.is_empty() or length <= 0 or length % 2 != 0 or length > 11520000 - _buffered
			or rate < 8000 or rate > 48000 or not data.get("mouth") is Array or data.mouth.size() > 3002):
		invalid_audio.emit()
		return
	var performance: Variant = data.get("performance", {})
	if not performance is Dictionary or not SpeechPerformance.valid(performance, float(length) / (2 * rate)):
		invalid_audio.emit()
		return
	_incoming = {"pcm": PackedByteArray(), "length": length, "rate": rate, "mouth": data.mouth,
			"performance":performance}
	_buffered += length
	_complete = false


func append(data: Dictionary) -> int:
	if _incoming.is_empty() or int(data.get("offset", -1)) != _incoming.pcm.size():
		invalid_audio.emit()
		return -1
	var bytes := Marshalls.base64_to_raw(data.get("data", ""))
	if bytes.is_empty() or bytes.size() > 16384 or bytes.size() > _incoming.length - _incoming.pcm.size():
		invalid_audio.emit()
		return -1
	_incoming.pcm.append_array(bytes)
	return _incoming.pcm.size()


func finish_segment() -> void:
	if _incoming.is_empty() or _incoming.pcm.size() != _incoming.length:
		invalid_audio.emit()
		return
	_queue.append(_incoming)
	_incoming = {}
	if _current.is_empty():
		_next()


func all_received() -> void:
	_complete = true
	if not busy():
		_next()


func _next() -> void:
	if not _current.is_empty():
		_buffered -= int(_current.length)
	_current = {}
	if _queue.is_empty():
		_player.stream = null
		set_process(false)
		if _avatar:
			if _complete:
				_avatar.clear_voice_mouth()
			else:
				_avatar.set_voice_pending()
		if _complete:
			_complete = false
			drained.emit()
		return
	_current = _queue.pop_front()
	var stream := AudioStreamWAV.new()
	stream.format = AudioStreamWAV.FORMAT_16_BITS
	stream.mix_rate = _current.rate
	stream.stereo = false
	stream.data = _current.pcm
	_current.erase("pcm")
	_player.stream = stream
	_latency = AudioServer.get_output_latency()
	_previous_position = 0.0
	if _avatar:
		_avatar.begin_voice_performance(_current.performance, _current.mouth, stream.get_length())
	_player.play()
	set_process(true)


func _process(_delta: float) -> void:
	if not _player.playing or not _avatar:
		return
	var audible := _player.get_playback_position() + AudioServer.get_time_since_last_mix() - _latency
	_previous_position = maxf(_previous_position, audible)
	var frames: Array = _current.mouth
	var index := mini(int(_previous_position / 0.04), frames.size() - 1)
	if index >= 0:
		_avatar.set_voice_mouth(clampf(float(frames[index]), 0, 1))
	if audible >= 0.0:
		_avatar.advance_voice_performance(_previous_position)


func stop() -> void:
	_player.stop()
	_player.stream = null
	_current = {}
	_incoming = {}
	_queue.clear()
	_buffered = 0
	_complete = false
	set_process(false)
	if _avatar:
		_avatar.clear_voice_mouth(true)

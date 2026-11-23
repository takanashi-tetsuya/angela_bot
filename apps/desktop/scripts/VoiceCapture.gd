extends Node
## Send bounded 16 kHz mono PCM from a private, muted microphone bus.

signal chunk_ready(bytes: PackedByteArray)
signal ended(has_voice: bool)
signal voice_interrupted

const RATE := 16000
const CHUNK_SIZE := 6400
var active := false
var watching := false
var _mic := AudioStreamPlayer.new()
var _capture := AudioEffectCapture.new()
var _bus := ""
var _rate := 48000
var _phase := 0
var _sum := 0.0
var _count := 0
var _bytes := PackedByteArray()
var _sent_samples := 0
var _voiced_samples := 0
var _silent_samples := 0


func _ready() -> void:
	add_child(_mic)
	set_process(false)


func start(stream: AudioStream = null, monitor_only := false) -> bool:
	if active:
		return true
	if stream == null and not ProjectSettings.get_setting("audio/driver/enable_input", false):
		return false
	if _bus.is_empty():
		_bus = "AngelaMicrophone%d" % get_instance_id()
		AudioServer.add_bus()
		var index := AudioServer.bus_count - 1
		AudioServer.set_bus_name(index, _bus)
		AudioServer.set_bus_mute(index, true)
		_capture.buffer_length = 2.0
		AudioServer.add_bus_effect(index, _capture)
		_mic.bus = _bus
	_rate = int(AudioServer.get_mix_rate())
	_phase = 0
	_sum = 0.0
	_count = 0
	_sent_samples = 0
	_voiced_samples = 0
	_silent_samples = 0
	_bytes.clear()
	_capture.clear_buffer()
	_mic.stream = stream if stream != null else AudioStreamMicrophone.new()
	_mic.play()
	watching = monitor_only
	active = true
	set_process(true)
	return true


func _process(_delta: float) -> void:
	var available := _capture.get_frames_available()
	if available <= 0:
		return
	var samples := _capture.get_buffer(available)
	var energy := 0.0
	for stereo in samples:
		var mono: float = 0.5 * (stereo.x + stereo.y)
		energy += mono * mono
		_sum += mono
		_count += 1
		_phase += RATE
		if _phase >= _rate:
			_phase -= _rate
			var sample := clampi(roundi(32767.0 * _sum / _count), -32768, 32767)
			_bytes.append(sample & 255)
			_bytes.append((sample >> 8) & 255)
			_sum = 0.0
			_count = 0
			_sent_samples += 1
			if not watching and _bytes.size() == CHUNK_SIZE:
				chunk_ready.emit(_bytes)
				_bytes = PackedByteArray()
			if (not watching and _sent_samples >= RATE * 30) or not active:
				if active:
					finish()
				return
	if watching:
		# Retain the beginning of an interruption locally until sustained voice is detected.
		if _bytes.size() > RATE:
			_bytes = _bytes.slice(_bytes.size() - RATE)
		if energy / samples.size() >= 0.0004:
			_voiced_samples += samples.size()
		else:
			_voiced_samples = 0
		if _voiced_samples >= _rate * 0.18:
			watching = false
			_sent_samples = _bytes.size() >> 1
			voice_interrupted.emit()
			while active and _bytes.size() >= CHUNK_SIZE:
				chunk_ready.emit(_bytes.slice(0, CHUNK_SIZE))
				_bytes = _bytes.slice(CHUNK_SIZE)
		return
	if energy / samples.size() >= 0.00016:
		_voiced_samples += samples.size()
		_silent_samples = 0
	else:
		_silent_samples += samples.size()
	if _voiced_samples >= _rate * 0.12 and _silent_samples >= _rate * 0.85:
		finish()


func finish() -> void:
	if active:
		if not _bytes.is_empty():
			chunk_ready.emit(_bytes)
			_bytes = PackedByteArray()
		var has_voice := _voiced_samples >= _rate * 0.12
		stop()
		ended.emit(has_voice)


func stop() -> void:
	active = false
	watching = false
	set_process(false)
	_mic.stop()
	_mic.stream = null
	_capture.clear_buffer()
	_bytes.clear()


func _exit_tree() -> void:
	stop()
	var index := AudioServer.get_bus_index(_bus) if not _bus.is_empty() else -1
	if index > 0:
		AudioServer.remove_bus(index)

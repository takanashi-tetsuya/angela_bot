extends Node
## Detect speech on the selected input and send bounded 16 kHz mono PCM.

signal chunk_ready(bytes: PackedByteArray)
signal ended(has_voice: bool)
signal speech_started
signal loudness(rms: float)
signal quiet_changed(quiet: bool)
signal device_failed

const RATE := 16000
const CHUNK_SIZE := 6400
var active := false
var watching := false
var _device_open := false
var _continuous_input := false
var _last_frame_ms := 0
var _next_device_check_ms := 0
var _last_sound_ms := 0
var _quiet := false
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
	if stream == null:
		if (not ProjectSettings.get_setting("audio/driver/enable_input", false)
				or AudioServer.get_driver_name() == "Dummy"):
			return false
		if AudioServer.set_input_device_active(true) != OK:
			# Godot sets the active flag before the driver's open call returns.
			AudioServer.set_input_device_active(false)
			return false
		_device_open = true
		stream = AudioStreamMicrophone.new()
	# The mixer drains the short native input ring even at low desktop frame rates.
	# Mute after the capture effect to keep microphone audio out of the speakers.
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
	_capture.clear_buffer()
	_mic.stream = stream
	_mic.play()
	if _rate <= 0:
		stop()
		return false
	_last_frame_ms = Time.get_ticks_msec()
	_next_device_check_ms = _last_frame_ms + 250
	_last_sound_ms = _last_frame_ms
	_quiet = false
	_phase = 0
	_sum = 0.0
	_count = 0
	_sent_samples = 0
	_voiced_samples = 0
	_silent_samples = 0
	_bytes.clear()
	_continuous_input = _device_open and monitor_only
	watching = monitor_only
	active = true
	set_process(true)
	return true


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if _device_open and now >= _next_device_check_ms:
		# PulseAudio can refuse a stream after its asynchronous open returned OK.
		# The mixer still produces silent frames in that case. Check that the
		# device itself is advancing, independently of the mixer's audio cursor.
		_next_device_check_ms = now + 250
		var raw_frames := AudioServer.get_input_frames_available()
		if raw_frames > 0 and not AudioServer.get_input_frames(raw_frames).is_empty():
			_last_frame_ms = now
		elif now - _last_frame_ms > 4000:
			stop()
			device_failed.emit()
			return
	var available := _capture.get_frames_available()
	if available <= 0:
		return
	var samples := _capture.get_buffer(available)
	if samples.is_empty():
		return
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
	var mean_square := energy / samples.size()
	loudness.emit(sqrt(mean_square))
	if mean_square > 0.00000001:
		_last_sound_ms = now
	var quiet := now - _last_sound_ms >= 4000
	if quiet != _quiet:
		_quiet = quiet
		quiet_changed.emit(quiet)
	if watching:
		# Retain the beginning of an interruption locally until sustained voice is detected.
		if _bytes.size() > RATE:
			_bytes = _bytes.slice(_bytes.size() - RATE)
		if mean_square >= 0.0004:
			_voiced_samples += samples.size()
		else:
			_voiced_samples = 0
		if _voiced_samples >= _rate * 0.18:
			watching = false
			_sent_samples = _bytes.size() >> 1
			speech_started.emit()
			while active and _bytes.size() >= CHUNK_SIZE:
				chunk_ready.emit(_bytes.slice(0, CHUNK_SIZE))
				_bytes = _bytes.slice(CHUNK_SIZE)
		return
	if mean_square >= 0.00016:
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
		if _continuous_input and has_voice:
			# Re-arm on the same device while waiting for recognition and playback.
			watching = true
			_sent_samples = 0
			_voiced_samples = 0
			_silent_samples = 0
		else:
			stop()
		ended.emit(has_voice)


func stop() -> void:
	active = false
	watching = false
	_continuous_input = false
	set_process(false)
	if _device_open:
		# End the microphone playback explicitly so a later mixer cleanup cannot
		# close the next recording after two rapid clicks.
		if _mic.has_stream_playback():
			_mic.get_stream_playback().stop()
		AudioServer.set_input_device_active(false)
		_device_open = false
	_mic.stop()
	_mic.stream = null
	_capture.clear_buffer()
	_bytes.clear()


func _exit_tree() -> void:
	stop()
	var index := AudioServer.get_bus_index(_bus) if not _bus.is_empty() else -1
	if index > 0:
		AudioServer.remove_bus(index)

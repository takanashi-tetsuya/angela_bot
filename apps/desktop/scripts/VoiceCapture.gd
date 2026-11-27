extends Node
## One open input while listening. Detect and stream utterances in audio time.

signal chunk_ready(bytes: PackedByteArray)
signal ended
signal speech_started
signal loudness(rms: float)
signal quiet_changed(quiet: bool)
signal device_failed
signal duration_limit

const RATE := 16000
const BLOCK := 320 # 20 ms mono PCM frames, independent of the desktop render rate.
const CHUNK_BYTES := BLOCK * 2 * 5
const PREROLL_BYTES := BLOCK * 2 * 12
const START_BLOCKS := 4
const UNCERTAIN_DUPLEX_BLOCKS := 9
const END_BLOCKS := 26
const MAX_BYTES := RATE * 2 * 300
const MIN_ONSET_RMS := 0.0025
const NOISE_WINDOW := 20
const WARMUP_BLOCKS := 8
const NATIVE_VAD := &"AngelaSpeechVad"

var active := false
var watching := false
var _device_open := false
var _last_frame_ms := 0
var _next_device_check_ms := 0
var _last_sound_ms := 0
var _quiet := false
var _mic := AudioStreamPlayer.new()
var _capture := AudioEffectCapture.new()
var _speaker := AudioEffectCapture.new()
var _echo := preload("res://scripts/VoiceEchoGuard.gd").new()
var _mic_bus := ""
var _speaker_bus := ""
var _speaker_recent := 0
var _rate := 48000
var _phase := 0
var _sum := 0.0
var _count := 0
var _block := PackedByteArray()
var _energy := 0.0
var _preroll := PackedByteArray()
var _packet := PackedByteArray()
var _utterance_bytes := 0
var _onset := 0
var _silence := 0
var _waiting_for_quiet := false
var _noise := 0.001
var _ambient := PackedFloat32Array()
var _ambient_raw := PackedFloat32Array()
var _raw_room_rms := 0.0
var _warmup := 0
var _turn_levels := PackedFloat32Array()
var _speech_level := 0.0
var _tail_voiced := PackedByteArray()
var _onset_voiced := false
var _onset_from_quiet := false
var _duplex_evidence := 0
var _onset_min := INF
var _onset_max := 0.0
var _low1 := 0.0
var _low2 := 0.0
var _pitch_frame := PackedFloat32Array()
var _has_native_vad := false
var _native_saw_voice := false


func _ready() -> void:
	add_child(_mic)
	set_process(false)


func route_playback(playback) -> void:
	_speaker_bus = _create_bus("AngelaSpeaker", _speaker, false)
	AudioServer.set_bus_effect_enabled(AudioServer.get_bus_index(_speaker_bus), 0, false)
	playback.set_output_bus(_speaker_bus)


func _create_bus(prefix: String, effect: AudioEffectCapture, mute: bool) -> String:
	var bus := prefix + str(get_instance_id())
	AudioServer.add_bus()
	var index := AudioServer.bus_count - 1
	AudioServer.set_bus_name(index, bus)
	AudioServer.set_bus_mute(index, mute)
	effect.buffer_length = 2.0
	AudioServer.add_bus_effect(index, effect)
	return bus


func start(stream: AudioStream = null) -> bool:
	if active:
		return true
	_rate = int(AudioServer.get_mix_rate())
	if _rate < RATE:
		return false
	if stream == null:
		if not ProjectSettings.get_setting("audio/driver/enable_input", false) or AudioServer.get_driver_name() == "Dummy":
			return false
		if AudioServer.set_input_device_active(true) != OK:
			AudioServer.set_input_device_active(false)
			return false
		_device_open = true
		stream = AudioStreamMicrophone.new()
	if _mic_bus.is_empty():
		_mic_bus = _create_bus("AngelaMicrophone", _capture, true)
		_mic.bus = _mic_bus
	if not _speaker_bus.is_empty():
		_speaker.clear_buffer()
		AudioServer.set_bus_effect_enabled(AudioServer.get_bus_index(_speaker_bus), 0, true)
	_capture.clear_buffer()
	_last_frame_ms = Time.get_ticks_msec()
	_next_device_check_ms = _last_frame_ms + 250
	_last_sound_ms = _last_frame_ms
	_quiet = false
	_phase = 0
	_count = 0
	_sum = 0.0
	_energy = 0.0
	_noise = 0.001
	_ambient.clear()
	_ambient_raw.clear()
	_raw_room_rms = 0.0
	_warmup = WARMUP_BLOCKS
	_low1 = 0.0
	_low2 = 0.0
	_has_native_vad = ClassDB.class_exists(NATIVE_VAD)
	if _has_native_vad:
		ClassDB.class_call_static(NATIVE_VAD, &"reset")
	_block.clear()
	listen_again()
	_mic.stream = stream
	_mic.play()
	active = true
	set_process(true)
	return true


func listen_again() -> void:
	watching = true
	_preroll.clear()
	_packet.clear()
	_utterance_bytes = 0
	_silence = 0
	_waiting_for_quiet = false
	_turn_levels.clear()
	_tail_voiced.clear()
	_speech_level = 0.0
	_native_saw_voice = false
	_reset_onset()


func _settled_background(rms: float, voiced: bool) -> bool:
	# A gain change or fan after speech onset can leave the microphone above
	# its old floor indefinitely. Look for a full endpoint window with little
	# amplitude modulation and either a level drop or little evidence of pitch.
	_speech_level = maxf(rms, _speech_level * 0.995)
	_turn_levels.append(rms)
	_tail_voiced.append(int(voiced))
	if _turn_levels.size() > END_BLOCKS:
		_turn_levels.remove_at(0)
		_tail_voiced.remove_at(0)
	if _turn_levels.size() < END_BLOCKS:
		return false
	var levels := _turn_levels.duplicate()
	levels.sort()
	var low := levels[2]
	var high := levels[levels.size()-3]
	if high > low * 1.95 + 0.0003:
		return false
	# Broad, stationary room noise may stay almost as loud as a soft word.
	# Voiced syllables at similar level retain the turn (e.g. a held vowel).
	var voiced_blocks := _tail_voiced.count(1)
	if high > _speech_level * 0.65 and voiced_blocks > 3:
		return false
	# Keep this background as the starting ambient window for the next turn.
	_ambient = _turn_levels.slice(-NOISE_WINDOW)
	_noise = levels[levels.size() / 5]
	return true


func _reset_onset() -> void:
	_onset = 0
	_onset_voiced = false
	_onset_from_quiet = false
	_duplex_evidence = 0
	_onset_min = INF
	_onset_max = 0.0


func _speech_band(bytes: PackedByteArray) -> float:
	# Remove rumble and slowly changing offsets for VAD. Whisper receives the
	# original unfiltered waveform. Also retain an 8 kHz frame for periodicity.
	var alpha := 1.0 - exp(-TAU * 120.0 / RATE)
	var energy := 0.0
	var pair := 0.0
	_pitch_frame.resize(BLOCK / 2)
	for i in BLOCK:
		var value := float(bytes.decode_s16(2*i)) / 32768.0
		_low1 += alpha * (value - _low1)
		var high := value - _low1
		_low2 += alpha * (high - _low2)
		high -= _low2
		energy += high * high
		pair += high
		if i % 2 == 1:
			_pitch_frame[i / 2] = pair * 0.5
			pair = 0.0
	return sqrt(energy / BLOCK)


func _has_pitch() -> bool:
	# Check for a periodic component between approximately 80 and 450 Hz.
	# Requiring an interior maximum rejects slowly drifting input offsets.
	var previous := 0.0
	var before := 0.0
	for lag in range(16, 102):
		var dot := 0.0
		var first := 0.0
		var second := 0.0
		for i in range(1, _pitch_frame.size()-lag, 2):
			# Pre-emphasis keeps low, coloured fan noise from resembling a
			# repeating human pitch on a short comparison window.
			var a := _pitch_frame[i] - 0.75 * _pitch_frame[i-1]
			var b := _pitch_frame[i+lag] - 0.75 * _pitch_frame[i+lag-1]
			dot += a*b
			first += a*a
			second += b*b
		var score := dot / sqrt(maxf(first*second, 0.00000000001))
		if previous >= 0.73 and previous >= before and previous >= score:
			return true
		before = previous
		previous = score
	return false


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if _device_open and now >= _next_device_check_ms:
		_next_device_check_ms = now + 250
		var frames := AudioServer.get_input_frames_available()
		if frames > 0 and not AudioServer.get_input_frames(frames).is_empty():
			_last_frame_ms = now
		elif now - _last_frame_ms > 4000:
			stop()
			device_failed.emit()
			return
	var speaker_frames := _speaker.get_frames_available()
	if speaker_frames > 0:
		var reference := _speaker.get_buffer(speaker_frames)
		_echo.push_reference(reference, _rate)
		for sample in reference:
			if absf(sample.x) + absf(sample.y) > 0.01:
				_speaker_recent = now + 500
				break
	var available := _capture.get_frames_available()
	if available <= 0:
		return
	var samples := _capture.get_buffer(available)
	for stereo in samples:
		_sum += 0.5 * (stereo.x + stereo.y)
		_count += 1
		_phase += RATE
		if _phase < _rate:
			continue
		_phase -= _rate
		var mono := _sum / _count
		_energy += mono * mono
		var sample := clampi(roundi(32767.0 * mono), -32768, 32767)
		_block.append(sample & 255)
		_block.append((sample >> 8) & 255)
		_sum = 0.0
		_count = 0
		if _block.size() == BLOCK * 2:
			_observe(_block, sqrt(_energy / BLOCK), now)
			_block = PackedByteArray()
			_energy = 0.0
			if not active:
				return


func _observe(bytes: PackedByteArray, rms: float, now: int) -> void:
	loudness.emit(rms)
	if rms > 0.0001:
		_last_sound_ms = now
	var quiet := now - _last_sound_ms >= 4000
	if quiet != _quiet:
		_quiet = quiet
		quiet_changed.emit(quiet)
	var echo := false
	if now < _speaker_recent and rms >= MIN_ONSET_RMS * 0.6:
		echo = _echo.resembles_playback(bytes, _raw_room_rms)
	else:
		_echo.advance_frame(bytes.size() / 16)
	var vad := -1
	if _has_native_vad:
		vad = int(ClassDB.class_call_static(NATIVE_VAD, &"classify", bytes))
	var raw_rms := rms
	rms = minf(raw_rms, _speech_band(bytes))
	if watching and now >= _speaker_recent and not _waiting_for_quiet:
		_ambient_raw.append(raw_rms)
		if _ambient_raw.size() > NOISE_WINDOW:
			_ambient_raw.remove_at(0)
		var raw_levels := _ambient_raw.duplicate()
		raw_levels.sort()
		_raw_room_rms = raw_levels[raw_levels.size() / 2]
		_ambient.append(rms)
		if _ambient.size() > NOISE_WINDOW:
			_ambient.remove_at(0)
		# The lower quintile includes pauses between phonemes. Loud syllables
		# therefore don't immediately raise the floor and hide the next word.
		var levels := _ambient.duplicate()
		levels.sort()
		_noise = levels[levels.size() / 5]
	var threshold := maxf(_noise * (1.45 if vad == 1 else 1.95), MIN_ONSET_RMS)
	if _waiting_for_quiet:
		_silence = _silence + 1 if rms < threshold * 0.6 or echo else 0
		var settled := false
		if not echo:
			settled = _settled_background(rms, vad == 1 or _has_pitch())
		if _silence >= END_BLOCKS or (settled and _silence == 0):
			listen_again()
		return
	if watching:
		if echo:
			bytes = bytes.duplicate()
			bytes.fill(0)
		_preroll.append_array(bytes)
		if _preroll.size() > PREROLL_BYTES:
			_preroll = _preroll.slice(-PREROLL_BYTES)
		if _warmup > 0:
			_warmup -= 1
			return # These first 160 ms stay in the 240 ms pre-roll.
		if rms < threshold or echo:
			_reset_onset()
			return
		_onset += 1
		_onset_min = minf(_onset_min, rms)
		_onset_max = maxf(_onset_max, rms)
		# A quiet near-end voice can be below the native classifier's level.
		# The pitch fallback still needs four consecutive above-floor blocks.
		# Device startup can change from digital silence straight to fairly
		# loud fan noise. WebRTC briefly reports that step as speech. Look for
		# a periodic voice before accepting a large step.
		_onset_from_quiet = _onset_from_quiet or _noise < 0.0005 or rms > maxf(0.012, 3.0 * _noise)
		var native_voice := vad == 1 and not _onset_from_quiet and _noise < 0.008
		_onset_voiced = _onset_voiced or native_voice or _has_pitch()
		if vad == 0 and not _onset_voiced and rms >= 0.012:
			return
		var required := START_BLOCKS
		if now < _speaker_recent and _raw_room_rms >= 0.003:
			_duplex_evidence += int(_echo.strong_near_end)
			if _duplex_evidence < 3:
				required = UNCERTAIN_DUPLEX_BLOCKS
		if _onset < required or (not _onset_voiced and (_onset_from_quiet or _onset_max < 2.2 * _onset_min)):
			return
		watching = false
		speech_started.emit() # Stops playback locally before any chunk is sent.
		if not active:
			return
		_packet = _preroll
		_preroll = PackedByteArray()
		_utterance_bytes = _packet.size()
	else:
		_packet.append_array(bytes)
		_utterance_bytes += bytes.size()
	_native_saw_voice = _native_saw_voice or (vad == 1 and not echo)
	var native_quiet := _native_saw_voice and vad == 0 and rms >= 0.012
	_silence = _silence + 1 if rms < threshold * 0.6 or echo or native_quiet else 0
	while active and _packet.size() >= CHUNK_BYTES:
		var part := _packet.slice(0, CHUNK_BYTES)
		_packet = _packet.slice(CHUNK_BYTES)
		chunk_ready.emit(part)
	var reached_limit := _utterance_bytes >= MAX_BYTES
	var ended_in_background := false
	if not echo:
		var voiced := vad == 1 or ((vad < 0 or rms < 0.012) and rms > threshold * 0.6 and _has_pitch())
		ended_in_background = _settled_background(rms, voiced)
		if native_quiet and _silence >= END_BLOCKS and _turn_levels.size() >= NOISE_WINDOW:
			_ambient = _turn_levels.slice(-NOISE_WINDOW)
			var sorted := _ambient.duplicate()
			sorted.sort()
			_noise = sorted[sorted.size()/5]
	else:
		_turn_levels.clear() # Playback alone cannot set the room's noise floor.
		_tail_voiced.clear()
	if active and (_silence >= END_BLOCKS or (ended_in_background and _silence == 0) or reached_limit):
		if not _packet.is_empty():
			chunk_ready.emit(_packet)
		if active:
			listen_again()
			_waiting_for_quiet = reached_limit
			ended.emit()
			if reached_limit:
				duration_limit.emit()


func stop() -> void:
	active = false
	watching = false
	set_process(false)
	if _device_open:
		if _mic.has_stream_playback():
			_mic.get_stream_playback().stop()
		AudioServer.set_input_device_active(false)
		_device_open = false
	_mic.stop()
	_mic.stream = null
	_capture.clear_buffer()
	_speaker.clear_buffer()
	_echo.clear()
	if _has_native_vad:
		ClassDB.class_call_static(NATIVE_VAD, &"reset")
	_has_native_vad = false
	_speaker_recent = 0
	if not _speaker_bus.is_empty():
		AudioServer.set_bus_effect_enabled(AudioServer.get_bus_index(_speaker_bus), 0, false)
	_block.clear()
	_packet.clear()
	_preroll.clear()


func _exit_tree() -> void:
	stop()
	for bus in [_mic_bus, _speaker_bus]:
		var index := AudioServer.get_bus_index(bus) if not bus.is_empty() else -1
		if index > 0:
			AudioServer.remove_bus(index)

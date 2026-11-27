extends SceneTree
## Exercise button preferences, stale results, echo rejection and duplex voice
## turn boundaries using the production VoiceControls and capture code.

class Peer extends Node:
	signal received(kind: String, data: Dictionary)
	signal availability_changed(value: bool)
	var authenticated := true
	var messages := []
	func send_event(kind: String, data: Dictionary) -> bool:
		messages.append([kind, data.duplicate()])
		return true

class Avatar extends Node:
	var voiced_gestures := false
	func clear_voice_mouth(_interrupted := false) -> void:
		pass

var time := 10000
var silent := PackedByteArray()
var talk := PackedByteArray()


func _initialize() -> void:
	call_deferred("_run")


func _feed(capture, bytes: PackedByteArray, rms: float, count: int) -> void:
	if rms > 0.0:
		bytes = bytes.duplicate()
		var noise := RandomNumberGenerator.new()
		noise.seed = 150
		var energy := 0.0
		for j in 320:
			energy += pow(float(bytes.decode_s16(2*j)) / 32768, 2)
		if energy == 0.0:
			for j in 320:
				var value := noise.randf_range(-0.8, 0.8)
				bytes.encode_s16(2*j, roundi(32767 * value))
				energy += value*value
		var scale := rms / sqrt(energy / 320)
		for j in 320:
			bytes.encode_s16(j*2, clampi(roundi(bytes.decode_s16(j*2) * scale), -32768, 32767))
	for i in count:
		time += 20
		capture._observe(bytes, rms, time)


func _noisy_frames(capture, rng: RandomNumberGenerator, offset: int, count: int, speech: bool,
		stronger_fan := false, fade_in := false) -> void:
	var bytes := PackedByteArray()
	bytes.resize(640)
	for frame in count:
		var energy := 0.0
		for i in 320:
			var t := (float(offset+frame) + i/320.0) * 0.02
			# Sub-100 Hz rumble + varying broadband fan + changing input bias.
			var air := rng.randf_range(-1.0,1.0) * (0.038 + 0.011 * sin(TAU*2.3*t))
			var value := air + 0.043*sin(TAU*62.0*t) + 0.026*sin(TAU*4.1*t)
			if stronger_fan:
				value *= 1.5
			if fade_in:
				value *= minf(1.0, (frame + i / 320.0) / 3.0)
			if speech:
				var syllable := 0.70 + 0.22 * cos(TAU*4*t) + 0.08*sin(TAU*7*t)
				var f := 175 + 18*sin(TAU*2*t)
				value += syllable * (0.15*sin(TAU*f*t) + 0.08*sin(TAU*410*t) + 0.05*cos(TAU*770*t))
			bytes.encode_s16(2*i, roundi(32767*value))
			energy += value*value
		time += 20
		capture._observe(bytes, sqrt(energy/320), time)


func _noisy_endpoint_regression() -> void:
	var capture := preload("res://scripts/VoiceCapture.gd").new()
	root.add_child(capture)
	var input := AudioStreamWAV.new()
	input.data = PackedByteArray([0,0])
	assert(capture.start(input))
	capture.set_process(false)
	var turns := {"start":0, "end":0}
	capture.speech_started.connect(func(): turns.start += 1)
	capture.ended.connect(func(): turns.end += 1)
	var rng := RandomNumberGenerator.new()
	rng.seed = 4000
	var zeros := PackedByteArray()
	zeros.resize(640)
	_feed(capture, zeros, 0, 20)
	_noisy_frames(capture, rng, 20, 100, false, false, true)
	assert(turns.start == 0, "Noise after opening a quiet device caused a false onset")
	_noisy_frames(capture, rng, 120, 42, true)
	assert(turns.start == 1 and turns.end == 0, "Voice was lost in changing room noise")
	_noisy_frames(capture, rng, 162, 12, false, true)
	_noisy_frames(capture, rng, 174, 36, true, true)
	assert(turns.end == 0, "Short hesitation split one question")
	_noisy_frames(capture, rng, 210, 75, false, true)
	assert(turns.start == 1 and turns.end == 1, "Persistently louder room blocked the sentence endpoint or restarted the turn")
	_noisy_frames(capture, rng, 285, 40, true, true)
	_noisy_frames(capture, rng, 325, 65, false, true)
	assert(turns.start == 2 and turns.end == 2, "Next question could not finish in the same room")
	# The player has just started but its acoustic delay is still unknown.
	# Keep this overlapping voice in pre-roll until it is distinguishable.
	capture._speaker_recent = time + 1500
	_noisy_frames(capture, rng, 390, 5, true, true)
	assert(turns.start == 2, "An unverified noisy overlap interrupted too soon")
	_noisy_frames(capture, rng, 395, 18, true, true)
	assert(turns.start == 3, "The player prevented genuine overlapping speech")
	capture.stop()
	capture.free()
	print("Two complete speech turns in fluctuating fan noise")


func _echo_test() -> void:
	var guard := preload("res://scripts/VoiceEchoGuard.gd").new()
	var speaker := PackedVector2Array()
	for i in 8500:
		var sample := 0.28 * sin(i * 0.066 + 0.000006 * i*i) + 0.22 * cos(i * 0.141 + 0.000003 * i*i)
		speaker.append(Vector2(sample, sample))
	guard.push_reference(speaker, 16000)
	var echo := PackedByteArray()
	var duet := PackedByteArray()
	echo.resize(640)
	duet.resize(640)
	for i in 320:
		var sample: float = speaker[7290 + i].x * 0.4
		echo.encode_s16(i * 2, roundi(sample * 32767))
		var human := 0.19 * sin(i * 0.041) + 0.09 * sin(i * 0.0871)
		duet.encode_s16(i * 2, roundi((sample + human) * 32767))
	assert(guard.resembles_playback(echo), "Delayed Angela speaker samples triggered barge-in")
	assert(not guard.resembles_playback(duet), "Near-end speech was masked by Angela's voice")
	for i in 320:
		echo.encode_s16(i * 2, roundi(echo.decode_s16(i * 2) * 0.032))
	assert(guard.resembles_playback(echo), "Soft speaker leakage opened a new turn")
	guard.clear()
	assert(not guard.resembles_playback(echo))
	guard.push_reference(speaker, 16000)
	for i in 320:
		echo.encode_s16(2*i, roundi(32767 * 0.4 * speaker[7290+i].x))
		var human := 0.45 * sin(i*0.096) + 0.21 * sin(i*0.043)
		duet.encode_s16(2*i, roundi(32767 * (0.4 * speaker[7610+i].x + human)))
	assert(guard.resembles_playback(echo, 0.01))
	assert(not guard.resembles_playback(duet, 0.01) and guard.strong_near_end,
			"Clear near-end voice should keep its fast interruption")


func _check_resampled_echo(speaker: PackedVector2Array, label: String, microphone := PackedVector2Array()) -> void:
	# The output mixer runs at 48 kHz. The mic sees another clock phase and a
	# delayed 16 kHz copy, as with a PipeWire speaker-monitor loopback.
	var guard := preload("res://scripts/VoiceEchoGuard.gd").new()
	var unmatched := 0
	var longest := 0
	var voiced := 0
	var delay := 4800 + 11
	if microphone.is_empty():
		microphone = speaker
	var block := PackedByteArray()
	block.resize(640)
	for pos in range(0, speaker.size() - 959, 960):
		guard.push_reference(speaker.slice(pos, pos + 960), 48000)
		if pos < delay:
			continue
		var energy := 0.0
		for i in 320:
			var j := pos - delay + 3 * i
			var value := (microphone[j].x + microphone[j+1].x + microphone[j+2].x) / 3.0
			block.encode_s16(i * 2, roundi(32767.0 * value))
			energy += value * value
		if sqrt(energy / 320) < 0.0025:
			guard.advance_frame(40)
			unmatched = 0
			continue
		voiced += 1
		unmatched = 0 if guard.resembles_playback(block) else unmatched + 1
		longest = maxi(longest, unmatched)
	print(label, ": ", voiced, " audible frames, longest echo miss ", longest * 20, " ms")
	assert(voiced > 15 and longest < 4, label + " triggered the 80 ms speech onset")


func _sibilant_regression() -> void:
	var speaker := PackedVector2Array()
	var microphone := PackedVector2Array()
	for i in 48000:
		var t := float(i) / 48000.0
		var envelope := 0.65 + 0.2 * sin(TAU * 7.0 * t) + 0.1 * sin(TAU * 17.3 * t)
		var formants := 0.08 * sin(TAU * 310.0 * t) + 0.4 * sin(TAU * (1990.0 + 600.0 * t) * t)
		formants += 0.27 * sin(TAU * 3720.0 * t) + 0.16 * sin(TAU * 5160.0 * t)
		var reflected := formants
		if t > 0.42 and t < 0.59:
			# A sibilant has little usable low-frequency signal. Independent
			# phase shifts in its high bands preserve the spoken energy envelope.
			formants = 0.45 * sin(TAU * (5500 + 350*t)*t) + 0.25 * sin(TAU * 6550*t)
			reflected = 0.44 * cos(TAU * (5500 + 350*t)*t) - 0.24 * sin(TAU * 6550*t)
		speaker.append(Vector2.ONE * formants * envelope)
		microphone.append(Vector2.ONE * reflected * envelope)
	_check_resampled_echo(speaker, "High-register synthetic speech", microphone)
	var path := OS.get_environment("ANGELA_ECHO_TEST_WAV")
	if path.is_empty():
		return
	var clip := AudioStreamWAV.load_from_file(path)
	assert(clip and not clip.stereo and clip.format == AudioStreamWAV.FORMAT_16_BITS)
	var pcm := clip.data
	speaker.clear()
	var count := floori(float(pcm.size() / 2 - 1) * 48000 / clip.mix_rate)
	for i in count:
		var at := float(i) * clip.mix_rate / 48000.0
		var j := floori(at)
		var value := lerpf(pcm.decode_s16(2*j), pcm.decode_s16(2*j+2), at-j) / 32768.0
		speaker.append(Vector2.ONE * value)
	_check_resampled_echo(speaker, "Synthesized Japanese Luna utterance")


func _run() -> void:
	_echo_test()
	_sibilant_regression()
	_noisy_endpoint_regression()
	var voice = preload("res://scenes/ExperimentalVoiceControls.tscn").instantiate()
	var peer := Peer.new()
	var avatar := Avatar.new()
	root.add_child(voice)
	root.add_child(peer)
	root.add_child(avatar)
	voice.setup(peer, avatar)
	var capture = voice.get_node("Capture")
	var read: CheckBox = voice.get_node("Read")
	var partial: Label = voice.get_node("Partial")
	assert(read.button_pressed and not capture.active)
	assert(peer.messages.back() == ["voice.configure", {"epoch":1, "enabled": true, "stream":true}])
	# Merely opening the microphone must not interrupt the current audible turn.
	voice.get_node("Playback")._incoming = {"length":200}
	var open_input := AudioStreamWAV.new()
	open_input.data = PackedByteArray([0, 0])
	voice.set_microphone_enabled(true, open_input)
	assert(not capture.active and not voice.microphone_enabled and not voice.input_available)
	assert(peer.messages.size() == 1, "Renderer opened input before Core negotiated live microphone support")
	peer.received.emit("voice.live.supported", {"enabled":true})
	assert(not voice.input_available)
	peer.received.emit("voice.live.supported", {})
	voice.set_microphone_enabled(true, open_input)
	assert(voice._epoch == 1 and voice.get_node("Playback").busy())
	voice.set_microphone_enabled(false)
	assert(not voice.get_node("Playback").busy())
	read.button_pressed = false
	peer.availability_changed.emit(false)
	peer.availability_changed.emit(true)
	assert(not peer.messages.back()[1].enabled and not read.button_pressed and not capture.active)
	assert(not voice.input_available)
	peer.received.emit("voice.live.supported", {})

	var input := AudioStreamWAV.new()
	input.format = AudioStreamWAV.FORMAT_16_BITS
	silent.resize(640)
	talk.resize(640)
	for i in 320:
		talk.encode_s16(2*i, roundi(8000 * sin(i * 0.05)))
	input.data = silent
	voice.set_microphone_enabled(true, input)
	capture.set_process(false) # Drive the actual VAD with deterministic 20 ms input.
	assert(capture.active and read.button_pressed and peer.messages.back()[1].enabled)
	# A low, steady room background must not start a turn. A softer voice
	# still opens one when the ambient level drops and adapts.
	var baseline_count: int = peer.messages.size()
	_feed(capture, silent, 0.007, 50)
	_feed(capture, silent, 0.009, 25)
	assert(capture.watching and peer.messages.size() == baseline_count)
	_feed(capture, silent, 0.0005, 50)
	var before: int = peer.messages.size()
	_feed(capture, talk, 0.006, 3)
	assert(peer.messages.size() == before)
	_feed(capture, talk, 0.006, 1)
	var epoch: int = voice._epoch
	assert(peer.messages[before] == ["voice.capture.begin", {"epoch":epoch, "language":"zh", "stream":true}])
	_feed(capture, talk, 0.17, 12)
	peer.received.emit("voice.transcript.partial", {"epoch":epoch, "text":"正在辨識"})
	assert(partial.text == "正在辨識")
	_feed(capture, silent, 0, 25)
	assert(not capture.watching)
	_feed(capture, silent, 0, 1)
	assert(capture.watching and capture.active and peer.messages.back()[0] == "voice.capture.end")
	var uploaded := 0
	for entry in peer.messages:
		if entry[0] == "voice.capture.chunk":
			assert(entry[1].offset == uploaded)
			uploaded += Marshalls.base64_to_raw(entry[1].data).size()
	assert(uploaded == (12 + 12 + 26) * 640) # Pre-roll includes the onset.
	_feed(capture, talk, 0.17, 4)
	assert(voice._epoch == epoch + 1 and partial.text.is_empty(), "Barge-in failed during ASR")
	peer.received.emit("voice.transcript.partial", {"epoch":epoch,"text":"已過時"})
	assert(partial.text.is_empty())
	# Hitting the maximum must allow this turn to complete, not cancel it
	# with the same ongoing sound before the next actual pause.
	capture._utterance_bytes = capture.MAX_BYTES - 640
	_feed(capture, talk, 0.17, 1)
	assert(peer.messages.back()[0] == "voice.capture.end")
	before = peer.messages.size()
	_feed(capture, talk, 0.17, 30)
	assert(peer.messages.size() == before)
	_feed(capture, silent, 0, 26)
	_feed(capture, talk, 0.17, 4)
	assert(peer.messages[before][0] == "voice.capture.begin")
	voice.set_microphone_enabled(false)
	assert(not capture.active and not read.button_pressed and not peer.messages.back()[1].enabled)
	voice.set_microphone_enabled(true, input)
	peer.availability_changed.emit(false)
	assert(not capture.active and not voice.microphone_enabled)
	peer.availability_changed.emit(true)
	assert(not capture.active and not peer.messages.back()[1].enabled)
	var saved := ConfigFile.new()
	assert(saved.load(voice.PREFERENCES) == OK and not saved.get_value("voice", "read_aloud"))
	print("Live microphone switch, duplex VAD and echo guard passed")
	quit()

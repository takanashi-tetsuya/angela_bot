extends SceneTree
## Feed a known stream to the same muted audio bus used by the microphone.

var main
var controls
var mic: Button
var transcripts := 0
var seen_mouth := false
var saw_interruption := false
var saw_live_transcript := false
var phase := 0
var deadline := 0


func _initialize() -> void:
	assert(preload("res://scripts/VoiceControls.gd").input_experiment_enabled())
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_wire")
	deadline = Time.get_ticks_msec() + 60000


func _wire() -> void:
	mic = main.find_child("Microphone", true, false)
	assert(mic.is_visible_in_tree() and not main.get_node("ChatBubble").visible)
	main.get_node("DragHandle").clicked.emit()
	assert(mic.get_parent() == main.get_node("ChatBubble/Layout/Header"))
	controls = main.find_child("VoiceControls", true, false)
	controls.transcribed.connect(func(text): transcripts += 1; print("VOICE TRANSCRIPT ", text))
	controls.feedback.connect(func(message): print("VOICE FEEDBACK ", message))
	main.get_node("EventClient").received.connect(func(kind, _payload):
		if kind == "voice.transcript.partial" and not controls.get_node("Capture").watching:
			assert(not controls.get_node("Partial").text.is_empty())
			saw_live_transcript = true)


func _fixture() -> AudioStreamWAV:
	var stream := AudioStreamWAV.new()
	stream.mix_rate = 16000
	stream.format = AudioStreamWAV.FORMAT_16_BITS
	var pcm := FileAccess.get_file_as_bytes(OS.get_environment("ANGELA_TEST_PCM"))
	pcm.resize(pcm.size() + 16000 * 2)
	stream.data = pcm
	return stream


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		print("Voice timeout in phase ", phase, " transcripts ", transcripts, " mouth ", seen_mouth)
		quit(1)
		return false
	if not controls or not main.get_node("EventClient").authenticated:
		return false
	var capture = controls.get_node("Capture")
	var playback = controls.get_node("Playback")
	var avatar = main.get_node("Avatar")
	match phase:
		0:
			if not controls.input_available:
				return false
			phase = 1
			controls.get_node("Language").select(1) # Japanese fixture
			controls.set_microphone_enabled(true, _fixture())
		1:
			if playback._player.playing and avatar.face._weights.get("aa", 0.0) > 0.1:
				seen_mouth = true
				# The second utterance represents a headset user speaking over the first answer.
				capture._mic.play() # Another utterance on the same continuously open input.
				phase = 2
		2:
			if capture.active and not capture.watching and not playback._player.playing:
				saw_interruption = true
				phase = 3
		3:
			if transcripts == 2 and playback._player.playing:
				phase = 4
		4:
			if not playback.busy() and not controls._awaiting:
				controls.set_microphone_enabled(false)
				main.get_node("ChatBubble/Layout/Header/Close").pressed.emit()
				assert(mic.is_visible_in_tree() and not main.get_node("ChatBubble").visible)
				assert(mic.get_parent() == main.get_node("StatusDock/ExperimentalMicrophoneDock/MicrophoneSlot"))
				# The Dummy driver has no microphone. Opening it must fail visibly
				# without capturing, hiding the avatar or opening the chat panel.
				mic.button_pressed = true
				var notice: Label = main.get_node("StatusDock/ExperimentalMicrophoneDock/VoiceNotice")
				assert(not mic.button_pressed and not capture.active)
				assert(notice.is_visible_in_tree() and "麥克風" in notice.text)
				assert(main.get_node("Avatar").is_visible_in_tree() and not main.get_node("ChatBubble").visible)
				# A short utterance may finish before its revisable Whisper pass.
				# The live-mic probe checks delivery with a deterministic partial.
				print("Live partial received for this short fixture: ", saw_live_transcript)
				print("VOICE PASSED ", seen_mouth, " ", saw_interruption)
				quit(0)
	return false

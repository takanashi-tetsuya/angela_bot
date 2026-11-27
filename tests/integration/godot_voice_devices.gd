extends SceneTree
## An actual microphone button press, real audio driver input, and audible playback.

var main
var mic: Button
var voice
var transcript := ""
var spoke_at := 0
var stage := 0
var timeout_at := 0
var peak_rms := 0.0
var ready_for_click := false
var turns := 0
var quiet_reported := false
var onsets := 0
var playback_last_heard_ms := 0
var onset_at := 0
var final_at := 0
var transcript_at := 0

func _initialize() -> void:
	assert(preload("res://scripts/VoiceControls.gd").input_experiment_enabled())
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_connect_ui")
	timeout_at = Time.get_ticks_msec() + 85000

func _connect_ui() -> void:
	mic = main.find_child("Microphone", true, false)
	voice = main.find_child("VoiceControls", true, false)
	voice.transcribed.connect(func(value):
		var notice: Label = main.get_node("StatusDock/ExperimentalMicrophoneDock/VoiceNotice")
		assert(notice.is_visible_in_tree() and notice.text.begins_with("聽到「"))
		transcript = value
		transcript_at = Time.get_ticks_msec())
	voice.reply_ready.connect(func(_text):
		var notice: Label = main.get_node("StatusDock/ExperimentalMicrophoneDock/VoiceNotice")
		assert(notice.is_visible_in_tree() and notice.text.begins_with("準備朗讀「"))
		print("DEVICE_REPLY_TEXT ", Time.get_ticks_msec()))
	voice.feedback.connect(func(value): print("DEVICE_FEEDBACK ", value))
	voice.get_node("Capture").loudness.connect(func(rms): peak_rms = maxf(peak_rms, rms))
	voice.get_node("Capture").speech_started.connect(_on_speech)
	voice.get_node("Capture").ended.connect(func():
		final_at = Time.get_ticks_msec()
		print("DEVICE_ENDPOINT ", roundi(Time.get_unix_time_from_system() * 1000)))
	voice.get_node("Playback").caption_changed.connect(func(text):
		if not text.is_empty():
			assert(not main.get_node("StatusDock/ExperimentalMicrophoneDock/VoiceNotice").visible)
			print("DEVICE_CAPTION ", text))
	voice.status_changed.connect(func(): print("DEVICE_STATUS ", voice.status))

func _on_speech() -> void:
	onset_at = Time.get_ticks_msec()
	onsets += 1
	if onsets > 2:
		printerr("Speaker echo started a third microphone turn")
		quit(1)
		return
	if onsets == 2:
		if stage != 1 or turns != 1:
			printerr("Angela's own speaker opened a new turn before the next test question")
			quit(1)
			return
		assert(Time.get_ticks_msec() - playback_last_heard_ms < 160, "Expected near-end speech during audible output")
		assert(not voice.get_node("Playback")._player.playing)
		print("DEVICE_DUPLEX_INTERRUPT")

func _click() -> void:
	for down in [true, false]:
		var button := InputEventMouseButton.new()
		button.position = mic.get_global_rect().get_center()
		button.button_index = MOUSE_BUTTON_LEFT
		button.button_mask = MOUSE_BUTTON_MASK_LEFT if down else 0
		button.pressed = down
		root.push_input(button, true)

func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() >= timeout_at:
		printerr("Timed out at stage ", stage, ", peak RMS ", peak_rms, ", transcript ", transcript)
		quit(1)
		return false
	if mic == null or not main.get_node("EventClient").authenticated:
		return false
	if voice.get_node("Playback")._player.playing:
		playback_last_heard_ms = Time.get_ticks_msec()
	match stage:
		0:
			if mic.disabled:
				return false
			if not ready_for_click:
				print("DEVICE_UI_READY")
				ready_for_click = true
			if not FileAccess.file_exists(OS.get_environment("ANGELA_HOME").path_join("click")):
				return false
			assert(not main.get_node("ChatBubble").visible and not mic.button_pressed)
			_click()
			assert(mic.button_pressed and voice.get_node("Capture").active)
			print("DEVICE_MIC_READY")
			stage = 1
		1:
			if voice.quiet and mic.text.ends_with("無聲") and not quiet_reported:
				quiet_reported = true
				print("DEVICE_SILENCE")
			if not transcript.is_empty() and voice.get_node("Playback")._player.playing:
				print("DEVICE_TRANSCRIPT ", transcript)
				turns += 1
				spoke_at = Time.get_ticks_msec()
				print("DEVICE_TURN onset=%d final=%d transcript=%d playing=%d peak=%.5f" %
					[onset_at, final_at, transcript_at, spoke_at, peak_rms])
				peak_rms = 0.0
				stage = 2
		2:
			if not FileAccess.file_exists(OS.get_environment("ANGELA_HOME").path_join("heard-%d" % turns)):
				return false
			if turns == 1 and Time.get_ticks_msec() - spoke_at >= 550:
				assert(onsets == 1)
				transcript = ""
				print("DEVICE_NEXT_TURN")
				stage = 1
			elif (turns == 2 and voice.status == "聆聽" and not voice.get_node("Playback").busy()
					and Time.get_ticks_msec() - playback_last_heard_ms > 550):
				assert(onsets == 2, "Speaker echo started a third microphone turn")
				_click()
				assert(not mic.button_pressed and not voice.get_node("Capture").active)
				assert(not voice.get_node("Playback").busy() and not main.get_node("ChatBubble").visible)
				print("DEVICE_MIC_CLOSED")
				stage = 3
		3:
			if FileAccess.file_exists(OS.get_environment("ANGELA_HOME").path_join("finish")):
				quit()
	return false

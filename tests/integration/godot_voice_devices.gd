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

func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_connect_ui")
	timeout_at = Time.get_ticks_msec() + 85000

func _connect_ui() -> void:
	mic = main.find_child("Microphone", true, false)
	voice = main.find_child("VoiceControls", true, false)
	voice.transcribed.connect(func(value): transcript = value)
	voice.feedback.connect(func(value): print("DEVICE_FEEDBACK ", value))
	voice.get_node("Capture").loudness.connect(func(rms): peak_rms = maxf(peak_rms, rms))
	voice.status_changed.connect(func(): print("DEVICE_STATUS ", voice.status))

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
			if voice.quiet and mic.text == "無聲" and not quiet_reported:
				quiet_reported = true
				print("DEVICE_SILENCE")
			if not transcript.is_empty() and voice.get_node("Playback")._player.playing:
				print("DEVICE_TRANSCRIPT ", transcript)
				turns += 1
				spoke_at = Time.get_ticks_msec()
				stage = 2
		2:
			if turns == 1 and voice.status == "聆聽":
				transcript = ""
				print("DEVICE_NEXT_TURN")
				stage = 1
			elif turns == 2 and Time.get_ticks_msec() - spoke_at > 650:
				_click()
				assert(not mic.button_pressed and not voice.get_node("Capture").active)
				assert(not voice.get_node("Playback").busy() and not main.get_node("ChatBubble").visible)
				print("DEVICE_MIC_CLOSED")
				stage = 3
		3:
			if FileAccess.file_exists(OS.get_environment("ANGELA_HOME").path_join("finish")):
				quit()
	return false

extends SceneTree
## A backend-free control/PCM workflow with exactly the production Main scene.
var main
var controls
var voice
var stage := 0
var deadline := 0
var heard_first := false
var heard_reply := false
const ID := "102030405060708090a0b0c0d0e0f001"

func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_setup")

func _setup() -> void:
	controls = main._autonomy_controls
	voice = main.get_node("ChatBubble/Layout/VoiceControls")
	deadline = Time.get_ticks_msec() + (180000 if OS.get_environment("ANGELA_TEST_LONG_SPEECH") == "1" else 18000)

func _process(_delta: float) -> bool:
	if controls == null:
		return false
	if Time.get_ticks_msec() > deadline:
		push_error("Autonomy speech UI probe timed out in stage %s" % stage)
		quit(1)
		return false
	match stage:
		0:
			if controls._open.disabled:
				return false
			assert(not voice.microphone_enabled)
			if not controls.visible:
				controls._open.pressed.emit()
			assert(controls.visible and controls._fields.enabled.button_pressed)
			if controls._client.speech_status_available:
				if "KDE 免打擾已開啟" not in controls._speech_status.text:
					return false
				assert(controls._speech_status.is_visible_in_tree())
			else:
				assert(not controls._speech_status.visible)
			controls._fields.daily_llm_budget.value = 2
			controls._fields.quiet_start.text = "29:00"
			controls.confirmed.emit()
			assert(controls.visible and not controls._error.text.is_empty())
			controls._fields.quiet_start.text = "23:15"
			controls.confirmed.emit()
			assert(not controls.visible)
			stage = 1
		1:
			if not main.get_node("SpeechCaption").visible:
				return false
			if OS.get_environment("ANGELA_TEST_PLAY_TO_END") == "1" and voice.autonomous_id != ID:
				assert(main.get_node("SpeechCaption").text == "ひと息つきましょうか。")
				heard_first = true
				return false
			if OS.get_environment("ANGELA_TEST_PLAY_TO_END") == "1":
				assert(heard_first)
			assert(voice.autonomous_id == ID and not voice.microphone_enabled)
			assert(main.get_node("SpeechCaption").text == "おかえりなさい。")
			assert(main._history.is_empty())
			main._send_chat("テスト")
			assert(voice.autonomous_id.is_empty() and not voice.get_node("Playback").busy())
			assert(not main.get_node("SpeechCaption").visible)
			stage = 2
		2:
			if main._history.size() < 2:
				return false
			assert(voice.autonomous_id.is_empty() and not voice.microphone_enabled)
			assert(main._history[0] == "你　テスト" and main._history[1] == "Angela　了解よ。")
			if OS.get_environment("ANGELA_TEST_PLAY_TO_END") == "1":
				if main.get_node("SpeechCaption").visible:
					assert(main.get_node("SpeechCaption").text == "了解よ。")
					heard_reply = true
				if not heard_reply or voice.get_node("Playback").busy():
					return false
			else:
				assert(not voice.get_node("Playback").busy())
			print("Autonomous playback, controls and interruption passed")
			quit()
	return false

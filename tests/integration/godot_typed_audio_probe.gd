extends SceneTree
## Submit text through the desktop UI and observe the production avatar and audio queue.

const REPLY := "こんにちは。こちらはアンジェラ。よく聞こえています。"
var main
var phase := 0
var deadline := 0
var peak_mouth := 0.0
var captions: Array[String] = []


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 85000


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		printerr("Timed out in typed speech probe: ", phase, " captions=", captions, " peak_mouth=", peak_mouth)
		quit(1)
		return false
	var chat: Control = main.get_node("ChatBubble")
	var input: LineEdit = chat.get_node("Layout/Composer/Input")
	var voice = chat.get_node("Layout/VoiceControls")
	if phase == 0 and input.editable:
		var expected := OS.get_environment("ANGELA_AVATAR_PATH")
		if not expected.is_empty():
			assert(main.get_node("Avatar").model_path == expected)
		assert(ProjectSettings.get_setting("audio/driver/enable_input") == false)
		assert(ProjectSettings.get_setting("angela/experimental/microphone") == false)
		assert(not voice.has_node("Capture"))
		chat.show()
		var mic := main.find_child("Microphone", true, false) as Control
		assert(mic == null or not mic.is_visible_in_tree())
		assert(voice.get_node("Read").button_pressed)
		input.text = "你好，請和我打招呼。"
		input.text_submitted.emit(input.text)
		phase = 1
	elif phase == 1:
		var caption: Label = main.get_node("SpeechCaption")
		if caption.is_visible_in_tree():
			if captions.is_empty() or captions.back() != caption.text:
				captions.append(caption.text)
			var avatar = main.get_node("Avatar")
			if avatar.face.voice_mouth > 0.0:
				for binding in avatar.face.model.expressions.get("aa", []):
					var mesh: MeshInstance3D = binding[0]
					peak_mouth = maxf(peak_mouth, mesh.get_blend_shape_value(binding[1]))
		elif "".join(captions) == REPLY and not voice.get_node("Playback").busy():
			assert(REPLY in chat.get_node("Layout/Message").text)
			assert(peak_mouth > 0.05, "The rendered mouth blend shape never opened during the caption")
			print("TYPED_JAPANESE_AUDIO caption=", "".join(captions), " peak_mouth=", peak_mouth)
			quit()
	return false

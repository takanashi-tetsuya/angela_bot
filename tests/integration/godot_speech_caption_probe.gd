extends SceneTree
## Exercise the production speech queue and desktop scene without a microphone.

var main
var output
var caption: Label
var observed: Array[String] = []

func _initialize() -> void:
	call_deferred("_exercise")

func _feed(text: String, finish: bool) -> void:
	var pcm := PackedByteArray()
	pcm.resize(12000) # 0.75 seconds at 8 kHz
	output.begin({"rate":8000, "length":pcm.size(), "mouth":[],
			"performance":{"text":text, "emotion":"neutral", "intensity":0.0}})
	output.append({"offset":0, "data":Marshalls.raw_to_base64(pcm)})
	if finish:
		output.finish_segment()

func _exercise() -> void:
	assert(not ProjectSettings.get_setting("angela/experimental/microphone", false))
	var buses := AudioServer.bus_count
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	var voice = main.get_node("ChatBubble/Layout/VoiceControls")
	assert(not voice.has_node("Capture") and not voice.has_node("Language") and not voice.has_node("Partial"))
	assert(not voice.has_method("set_microphone_enabled") and not voice.microphone_enabled)
	assert(main.find_child("Microphone", true, false) == null and main.find_child("VoiceNotice", true, false) == null)
	for path in ["res://scenes/ExperimentalVoiceControls.tscn", "res://scripts/VoiceCapture.gd", "res://scripts/VoiceEchoGuard.gd"]:
		assert(not ResourceLoader.has_cached(path), "Output profile loaded %s" % path)
	assert(AudioServer.bus_count == buses, "Playback initialized an experimental input or echo bus")
	output = voice.get_node("Playback")
	caption = main.get_node("SpeechCaption")
	output.caption_changed.connect(func(value): observed.append(value))
	var chat: Control = main.get_node("ChatBubble")
	var share: Button = main._perception_controls._indicator
	main.get_node("EventClient").autonomy_available = true
	main._perception_controls._event("autonomy.perception.status", {"state":"active"})
	assert(not caption.visible and not chat.visible and share.is_visible_in_tree())
	_feed("こんにちは。", false)
	await process_frame
	assert(not caption.visible)
	output.finish_segment()
	_feed("次の文を読んでいるわ。", true)
	output.all_received()
	for frame in range(180):
		await process_frame
		if caption.visible:
			break
	assert(caption.visible and caption.text == "こんにちは。")
	assert(not chat.visible and not caption.get_global_rect().intersects(share.get_global_rect()))
	var mask := Image.create_empty(root.size.x, root.size.y, false, Image.FORMAT_RGBA8)
	mask.fill(Color.WHITE)
	caption.restore_input_pixels(mask)
	var pixels := root.get_final_transform()
	assert(mask.get_pixelv(Vector2i(pixels * caption.get_global_rect().get_center())).a == 0)
	assert(mask.get_pixelv(Vector2i(pixels * share.get_global_rect().get_center())).a == 1)
	chat.show()
	await process_frame
	assert(caption.visible and not caption.get_global_rect().intersects(chat.get_global_rect()))
	assert(caption.get_global_rect().position.y >= 0)
	chat.hide()
	await output.drained
	assert(observed == ["こんにちは。", "次の文を読んでいるわ。", ""])
	assert(not caption.visible and not chat.visible)
	_feed("ここで話を止めるわ。", true)
	await output.caption_changed
	_feed("この文は再生しないわ。", true)
	output.stop()
	assert(not caption.visible and not output.busy() and share.is_visible_in_tree())
	assert(AudioServer.bus_count == buses)
	await create_timer(0.2).timeout
	assert(not observed.has("この文は再生しないわ。"))
	print("Audible captions passed")
	quit()

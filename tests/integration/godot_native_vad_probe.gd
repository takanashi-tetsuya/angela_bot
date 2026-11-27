extends SceneTree

const VAD := &"AngelaSpeechVad"

func _initialize() -> void:
	if not ClassDB.class_exists(VAD) or not ClassDB.class_exists(&"AngelaWaylandInput"):
		quit(2)
		return
	# Existing input-region calls continue to decline a non-Wayland display.
	if ClassDB.class_call_static(&"AngelaWaylandInput", &"apply_frame", PackedByteArray(), 0, 0, 0, 0):
		quit(4)
		return
	var silence := PackedByteArray()
	silence.resize(640)
	if int(ClassDB.class_call_static(VAD, &"classify", PackedByteArray([1]))) != -1:
		quit(3)
		return
	for path in OS.get_cmdline_user_args():
		var pcm := FileAccess.get_file_as_bytes(path)
		var speech_frames := 0
		var noise_frames := 0
		var unavailable := 0
		for offset in range(0, pcm.size() - 639, 640):
			match int(ClassDB.class_call_static(VAD, &"classify", pcm.slice(offset, offset + 640))):
				1: speech_frames += 1
				0: noise_frames += 1
				-1: unavailable += 1
		print("VAD ", path.get_file(), " ", speech_frames, " ", noise_frames, " ", unavailable)
	# Discard adaptation and confirm reinitialization in the same process.
	ClassDB.class_call_static(VAD, &"reset")
	ClassDB.class_call_static(VAD, &"reset")
	print("AFTER_RESET ", ClassDB.class_call_static(VAD, &"classify", silence))
	quit()

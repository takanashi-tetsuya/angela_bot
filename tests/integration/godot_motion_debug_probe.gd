extends SceneTree
## Exercise the local preview with the real desktop scene and its existing input path.

var deadline := 0


func _initialize() -> void:
	deadline = Time.get_ticks_msec() + 12000
	call_deferred("_exercise")


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() >= deadline:
		push_error("Motion debug controls did not complete")
		quit(1)
	return false


func _key(code: Key) -> void:
	for down in [true, false]:
		var event := InputEventKey.new()
		event.keycode = code
		event.pressed = down
		root.push_input(event, true)


func _click(control: Control) -> void:
	for down in [true, false]:
		var event := InputEventMouseButton.new()
		event.position = control.get_global_rect().get_center()
		event.button_index = MOUSE_BUTTON_LEFT
		event.button_mask = MOUSE_BUTTON_MASK_LEFT if down else 0
		event.pressed = down
		root.push_input(event, true)


func _exercise() -> void:
	var main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	await process_frame
	var panel = main.get_node("MotionDebugPanel")
	var avatar = main.get_node("Avatar")
	var bubble: Control = main.get_node("ChatBubble")
	var picker: OptionButton = panel.get_node("Layout/Preview/Motion")
	var readout: Label = panel.get_node("Layout/Scroll/Readout")
	assert(not panel.visible and not panel.is_processing() and not bubble.visible)
	_key(KEY_F3)
	await process_frame
	assert(panel.visible and panel.is_processing() and not bubble.visible)
	assert(main.get_global_rect().encloses(panel.get_global_rect()))
	assert(not panel.get_global_rect().intersects(avatar.get_global_rect()))
	var offered: Array = []
	for index in picker.item_count:
		offered.append(picker.get_item_metadata(index))
	var snapshot: Dictionary = avatar.motion_snapshot()
	for layer in ["base", "upper", "head"]:
		assert(not snapshot.available[layer].is_empty())
		for id in snapshot.available[layer]:
			assert(id in offered)
	assert("walk" in offered)
	picker.select(offered.find("walk"))
	_click(panel.get_node("Layout/Preview/Play"))
	await create_timer(0.45).timeout
	assert(avatar.motion_snapshot().base == "walk" and "walk" in readout.text)
	for id in ["palm_up", "tilt"]:
		assert(id in offered)
		picker.select(offered.find(id))
		_click(panel.get_node("Layout/Preview/Play"))
	await create_timer(0.3).timeout
	snapshot = avatar.motion_snapshot()
	assert(snapshot.base == "walk" and snapshot.gestures.upper == "palm_up" and snapshot.gestures.head == "tilt")
	assert(snapshot.weights.upper > 0.0 and snapshot.weights.head > 0.0)
	assert("palm_up" in readout.text and "tilt" in readout.text and snapshot.cooldowns.has("palm_up"))
	assert("冷卻" in readout.text and "%" in readout.text and "候選評分" in readout.text)
	_click(panel.get_node("Layout/Preview/Reset"))
	assert(avatar.motion_snapshot().base == "idle")
	await create_timer(0.35).timeout
	# Closing the gaze preview must preserve the independent upper-body gesture from Core.
	main.get_node("EventClient").received.emit("avatar.behavior", {
		"activity":"conversation", "emotion":"curious", "intensity":0.7,
		"attention":"user", "gesture_intensity":0.5})
	await create_timer(0.3).timeout
	assert(avatar.motion_snapshot().gestures.upper == "explain")
	panel.gaze_menu.get_popup().id_pressed.emit(1)
	assert(avatar.motion_snapshot().attention == "target")
	_click(panel.get_node("Layout/Header/Close"))
	assert(not panel.visible and not panel.is_processing() and not bubble.visible)
	assert(avatar.motion_snapshot().activity == "conversation" and avatar.motion_snapshot().attention == "user")
	await create_timer(0.45).timeout
	assert(avatar.motion_snapshot().gestures.upper == "explain" and avatar.motion_snapshot().weights.upper > 0.0)
	main.get_node("EventClient").availability_changed.emit(false)
	assert(avatar.motion_snapshot().base == "idle" and avatar.motion_snapshot().emotion == "neutral")

	_click(main.get_node("DragHandle"))
	assert(bubble.visible)
	_key(KEY_F3)
	await process_frame
	assert(panel.visible and not bubble.visible)
	_key(KEY_ESCAPE)
	assert(not panel.visible and bubble.visible)
	print("Motion debug controls passed")
	quit()

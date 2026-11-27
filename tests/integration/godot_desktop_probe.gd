extends SceneTree
## Drives the actual scene controls while the Python test acts as the core.

var main
var phase := 0
var deadline := 0

class MotionProbe extends "res://scripts/DesktopMotion.gd":
	var requests := 0

	func _ready() -> void:
		set_process(false)

	func is_enabled() -> bool:
		return true

	func request_walk() -> bool:
		requests += 1
		return true


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	main.get_node("DesktopMotion").free()
	var motion := MotionProbe.new()
	motion.name = "DesktopMotion"
	main.add_child(motion)
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 10000


func _button(pos: Vector2, down: bool) -> void:
	var event := InputEventMouseButton.new()
	event.position = pos
	event.button_index = MOUSE_BUTTON_LEFT
	event.button_mask = MOUSE_BUTTON_MASK_LEFT if down else 0
	event.pressed = down
	root.push_input(event, true)


func _pointer_controls() -> void:
	var bubble: Control = main.get_node("ChatBubble")
	var handle: Control = main.get_node("DragHandle")
	var pos := handle.get_global_rect().get_center()
	assert(not bubble.visible)
	_button(pos, true)
	var motion := InputEventMouseMotion.new()
	motion.position = pos + Vector2(14, 0)
	motion.relative = Vector2(14, 0)
	motion.button_mask = MOUSE_BUTTON_MASK_LEFT
	root.push_input(motion, true)
	_button(pos, false)
	assert(not bubble.visible)
	_button(pos, true)
	_button(pos, false)
	assert(bubble.visible)
	var escape := InputEventKey.new()
	escape.keycode = KEY_ESCAPE
	escape.pressed = true
	root.push_input(escape, true)
	assert(not bubble.visible)
	_button(pos, true)
	_button(pos, false)
	assert(bubble.visible)


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		push_error("Timed out in desktop probe phase %d (dialog visible %s, pending %d)" % [
			phase, main.get_node("ApprovalDialog").visible, main._approvals.size()])
		quit(1)
		return false
	var layout = main.get_node("ChatBubble/Layout")
	var avatar = main.get_node("Avatar")
	var dialog: ConfirmationDialog = main.get_node("ApprovalDialog")
	match phase:
		0:
			if layout.get_node("Composer/Input").editable:
				_pointer_controls()
				phase = 8 # Let the newly visible container lay out its buttons.
		8:
			var close_at: Vector2 = layout.get_node("Header/Close").get_global_rect().get_center()
			_button(close_at, true)
			_button(close_at, false)
			assert(not main.get_node("ChatBubble").visible and avatar.is_visible_in_tree())
			var reopen_at: Vector2 = main.get_node("DragHandle").get_global_rect().get_center()
			_button(reopen_at, true)
			_button(reopen_at, false)
			assert(main.get_node("ChatBubble").visible)
			avatar.skill_yaw = 155.0 # A screen turn finished just before the conversation.
			layout.get_node("Composer/Input").text_submitted.emit("你好 Angela")
			phase = 1
		1:
			if layout.get_node("Message").text == "你　你好 Angela\n\nAngela　你好，我們去散步。" and avatar.face.emotion == "happy":
				if not avatar.face.speaking or avatar.motion.action != "speak":
					push_error("Avatar state did not reach facial and animation controls.")
					quit(1)
					return false
				assert(is_zero_approx(avatar.skill_yaw))
				assert(main.get_node("DesktopMotion").requests == 0)
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(4)
				var editor = main.get_node("ToolArguments")
				assert(editor.visible)
				editor._path.text = "notes.md"
				editor._content.text = "line one\nline two"
				editor.get_ok_button().pressed.emit()
				phase = 7
		7:
			var editor = main.get_node("ToolArguments")
			if not editor.visible:
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(5)
				editor._path.text = "https://docs.godotengine.org/en/stable/classes/class_skeleton3d.html"
				editor.get_ok_button().pressed.emit()
				phase = 2
		2:
			if dialog.visible and '"notes.md"' in dialog.get_node("Details").text:
				assert("line two" in dialog.get_node("Details").text)
				dialog.get_ok_button().pressed.emit()
				phase = 3
		3:
			if dialog.visible and '"GET"' in dialog.get_node("Details").text:
				dialog.get_cancel_button().pressed.emit()
				phase = 4
		4:
			if "已拒絕" in layout.get_node("Feedback").text and "declined" in layout.get_node("Feedback").text and not avatar.face.speaking:
				var motion = main.get_node("DesktopMotion")
				assert(motion.requests == 1 and avatar.motion.action == "idle")
				motion.walking_changed.emit(true)
				assert(avatar.motion.action == "walk")
				main._on_event("avatar.action", {"action": "remind"})
				assert(avatar.motion.action == "walk")
				motion.walking_changed.emit(false)
				assert(avatar.motion.action == "remind")
				if "你好，我們去散步。" not in layout.get_node("Message").text:
					push_error("The tool result displaced chat history.")
					quit(1)
					return false
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(5)
				main.get_node("ToolArguments").get_ok_button().pressed.emit()
				phase = 5
		5:
			if dialog.visible:
				# Signal that we have a pending request before the peer disconnects.
				layout.get_node("Composer/Input").text_submitted.emit("disconnect")
				phase = 6
		6:
			if not dialog.visible and not layout.get_node("Composer/Input").editable:
				print("Desktop probe passed")
				quit(0)
	return false

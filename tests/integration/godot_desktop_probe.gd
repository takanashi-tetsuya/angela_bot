extends SceneTree
## Drives the actual scene controls while the Python test acts as the core.

var main
var phase := 0
var deadline := 0


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 10000


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		push_error("Timed out in desktop probe phase %d" % phase)
		quit(1)
		return false
	var layout = main.get_node("ChatBubble/Layout")
	var expression = main.get_node("Avatar/Art/Expression")
	var dialog: ConfirmationDialog = main.get_node("ApprovalDialog")
	match phase:
		0:
			if layout.get_node("Composer/Input").editable:
				if not main.get_node("Avatar/Art/Sprite").texture is ImageTexture:
					push_error("The external PNG did not load.")
					quit(1)
					return false
				layout.get_node("Composer/Input").text_submitted.emit("你好 Angela")
				phase = 1
		1:
			if layout.get_node("Message").text == "你　你好 Angela\n\nAngela　你好，我們去散步。" and expression.expression == "happy":
				if expression.mouth_open != 0.5 or main.get_node("Avatar/Motion").current_animation != "talk":
					push_error("Avatar state did not reach facial and animation controls.")
					quit(1)
					return false
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(0)
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(1)
				phase = 2
		2:
			if dialog.visible and '"uname"' in dialog.dialog_text:
				dialog.get_ok_button().pressed.emit()
				phase = 3
		3:
			if dialog.visible and '"date"' in dialog.dialog_text:
				dialog.get_cancel_button().pressed.emit()
				phase = 4
		4:
			if layout.get_node("Feedback").text == "已拒絕　declined" and expression.expression == "neutral":
				if "你好，我們去散步。" not in layout.get_node("Message").text:
					push_error("The tool result displaced chat history.")
					quit(1)
					return false
				layout.get_node("Header/Tools").get_popup().id_pressed.emit(0)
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

extends SceneTree
## Submit a chat through the real scene and observe the rendered avatar during the walk.

var main


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_listen")


func _listen() -> void:
	var avatar = main.get_node("Avatar")
	var motion = main.get_node("DesktopMotion")
	motion.walking_changed.connect(func(moving): print("MOTION_ANIMATION ", moving, " ", avatar.motion.action))
	if OS.get_environment("ANGELA_DESKTOP_TOKEN").is_empty():
		return
	var client = main.get_node("EventClient")
	if not client.authenticated:
		await client.availability_changed
	main.get_node("DragHandle").clicked.emit()
	var input: LineEdit = main.get_node("ChatBubble/Layout/Composer/Input")
	input.text = "/action walk"
	input.text_submitted.emit(input.text)

extends SceneTree
## Exercise the normal chat composer and confirmation button against a live task service.

var main
var submitted := false
var approved := false
var finished := false
var seen := {}
var deadline := 0

func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	main.get_node("EventClient").received.connect(_observe)
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 35000

func _observe(kind: String, _data: Dictionary) -> void:
	seen[kind] = true
	if kind == "agent.task_completed":
		finished = true

func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		push_error("Autonomous task UI timed out: %s" % [seen.keys()])
		quit(1)
		return false
	var input: LineEdit = main.get_node("ChatBubble/Layout/Composer/Input")
	var dialog: ConfirmationDialog = main.get_node("ApprovalDialog")
	if not submitted and input.editable:
		main.get_node("DragHandle").clicked.emit()
		submitted = true
		input.text_submitted.emit("/task create 更新便條 --write note.md hello")
		main.get_node("DragHandle").clicked.emit()
	elif not approved and dialog.visible:
		assert(not main.get_node("ChatBubble").visible)
		var text: String = dialog.get_node("Details").text
		if not ("自主任務" in text and "note.md" in text and "hello" in text):
			push_error("Missing task-bound approval details")
			quit(1)
		approved = true
		dialog.get_ok_button().pressed.emit()
	elif finished:
		for required in ["agent.planning", "agent.working", "agent.awaiting_approval"]:
			if not seen.has(required):
				push_error("Missing " + required)
				quit(1)
				return false
		if approved:
			print("Autonomous task approved and completed")
			quit()
	return false

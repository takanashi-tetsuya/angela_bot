extends SceneTree
## A real Main scene opens the negotiated work, changes its order and handles stale UI state.

var main
var stage := 0
var deadline := 0


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 20000


func _process(_delta: float) -> bool:
	if Time.get_ticks_msec() > deadline:
		push_error("Timed out waiting for board stage %d" % stage)
		quit(1)
		return false
	var board = main._shared_board
	if stage == 0 and main._board_menu_index >= 0:
		main._request_tool(main._board_menu_index)
		stage = 1
	elif stage == 1 and board._version >= 2:
		if (board._order != ["sea", "moon", "forest"] or not "Angela" in board._history.text
				or board._palette.get_child(0).color.to_html(false) != "557f9c"):
			push_error("Missing character edit")
			quit(1)
			return false
		board._cards.select(0)
		board._cards.item_selected.emit(0)
		board._down.pressed.emit()
		stage = 2
	elif stage == 2 and board._version == 3:
		main.get_node("EventClient").send_event("mind.board.edit", {
			"request_id":"cafebabecafebabecafebabecafebabe", "version":2, "order":["forest","sea","moon"]})
		stage = 3
	elif stage == 3 and "重新選擇" in board._caption.text:
		if board._order != ["moon", "sea", "forest"] or not "你" in board._history.text:
			push_error("Stale request replaced the user's edit")
			quit(1)
		else:
			print("Shared board round trip passed")
			quit()
	return false

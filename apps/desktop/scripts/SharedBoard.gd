extends AcceptDialog
## Versioned work shared with Angela. Only card identifiers cross this interface.

const LABELS := {"moon":"月亮", "sea":"海洋", "forest":"森林"}
const AUTHORS := {"seed":"初始排列", "angela":"Angela", "user":"你"}

var _client
var _cards := ItemList.new()
var _palette := HBoxContainer.new()
var _caption := Label.new()
var _history := Label.new()
var _order: Array = []
var _version := -1
var _waiting := false
var _up := Button.new()
var _down := Button.new()


func attach(client) -> void:
	_client = client
	title = "共享展牆"
	get_ok_button().text = "關閉"
	var layout := VBoxContainer.new()
	layout.custom_minimum_size = Vector2(270, 240)
	add_child(layout)
	layout.add_child(_caption)
	layout.add_child(_palette)
	for i in 3:
		var tile := ColorRect.new()
		tile.custom_minimum_size = Vector2(64, 38)
		tile.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		_palette.add_child(tile)
	_cards.custom_minimum_size.y = 80
	layout.add_child(_cards)
	var controls := HBoxContainer.new()
	layout.add_child(controls)
	_up.text = "上移"
	_down.text = "下移"
	for button in [_up, _down]:
		controls.add_child(button)
	_up.pressed.connect(_move.bind(-1))
	_down.pressed.connect(_move.bind(1))
	var refresh := Button.new()
	refresh.text = "重新載入"
	refresh.pressed.connect(_read)
	controls.add_child(refresh)
	layout.add_child(_history)
	_cards.item_selected.connect(func(_index): _buttons())
	client.received.connect(_receive)
	client.availability_changed.connect(func(online):
		if not online:
			_version = -1
			hide())


func open_board() -> void:
	popup_centered()
	_read()


func _read() -> void:
	_waiting = true
	_buttons()
	_client.send_event("mind.board.read", {})


func _buttons() -> void:
	var selection := _cards.get_selected_items()
	var index := selection[0] if not selection.is_empty() else -1
	_up.disabled = _waiting or index <= 0
	_down.disabled = _waiting or index < 0 or index >= _order.size() - 1


func _move(delta: int) -> void:
	var indices := _cards.get_selected_items()
	if _waiting or indices.is_empty() or _version < 0:
		return
	var index := indices[0]
	var dest := index + delta
	if dest < 0 or dest >= _order.size():
		return
	var proposed := _order.duplicate()
	proposed[index] = _order[dest]
	proposed[dest] = _order[index]
	_waiting = true
	_buttons()
	_client.send_event("mind.board.edit", {"version":_version, "order":proposed,
		"request_id":Crypto.new().generate_random_bytes(16).hex_encode()})


func _receive(kind: String, data: Dictionary) -> void:
	if kind != "mind.board.state":
		return
	var board: Dictionary = data.current
	var selected := _cards.get_selected_items()
	var previous: String = _order[selected[0]] if not selected.is_empty() else ""
	_order = board.order
	_version = int(board.version)
	_cards.clear()
	for index in _order.size():
		var card: String = _order[index]
		var tile: ColorRect = _palette.get_child(index)
		tile.color = Color.from_string(data.colors[card], Color.WHITE)
		tile.tooltip_text = LABELS[card]
		_cards.add_item(LABELS[card])
	if previous in _order:
		_cards.select(_order.find(previous))
	_caption.text = "版本 %d · %s" % [_version, AUTHORS[board.editor]]
	if data.conflict:
		_caption.text += " · 排列已更新，請重新選擇。"
	var changes := PackedStringArray()
	for entry in data.history:
		var titles := PackedStringArray()
		for card in entry.order:
			titles.append(LABELS[card])
		changes.append("v%d　%s　%s" % [int(entry.version), AUTHORS[entry.editor], " / ".join(titles)])
	_history.text = "\n".join(changes)
	_waiting = false
	_buttons()

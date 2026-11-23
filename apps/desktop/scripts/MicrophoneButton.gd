extends Button
## The same microphone stays beside the avatar when the chat panel opens or closes.

var _voice
var _bubble: Control
var _slot: Control
var _note: Label
var _notice_timer: Timer
var _level := 0


func attach(voice, bubble: Control, note: Label) -> void:
	_voice = voice
	_bubble = bubble
	_slot = get_parent()
	_note = note
	_notice_timer = Timer.new()
	_notice_timer.one_shot = true
	add_child(_notice_timer)
	_notice_timer.timeout.connect(_clear_notice)
	voice.feedback.connect(_notice)
	voice.status_changed.connect(_sync)
	voice.get_node("Capture").loudness.connect(_meter)
	_bubble.visibility_changed.connect(_place)
	toggled.connect(_toggle)
	_sync()


func _toggle(enabled: bool) -> void:
	_note.text = ""
	_notice_timer.stop()
	_voice.set_continuous(enabled, "zh")


func _place() -> void:
	# Reuse one button in the panel header, so chat and microphone never overlap.
	if not is_inside_tree() or not _bubble.is_inside_tree():
		return
	if _bubble.visible:
		var header := _bubble.get_node("Layout/Header")
		reparent(header, false)
		header.move_child(self, 1)
	else:
		reparent(_slot, false)
	_sync()


func _sync() -> void:
	disabled = _voice.get_node("HandsFree").disabled
	var listening: bool = _voice.get_node("HandsFree").button_pressed
	set_pressed_no_signal(listening)
	text = _voice.status if listening else ""
	accessibility_name = "停止語音對話" if listening else "開啟麥克風並開始中文語音對話"
	tooltip_text = "等待連接 Angela 語音服務" if disabled else accessibility_name
	var silent: bool = listening and _voice.quiet and _voice.status == "聆聽"
	if silent:
		text = "無聲"
		tooltip_text = "收不到聲音，請檢查 KDE 麥克風靜音和輸入裝置。再次點擊可停止。"
	_note.visible = not _bubble.visible and (silent or not _notice_timer.is_stopped())
	if silent:
		_note.text = "收不到聲音，請檢查 KDE 麥克風靜音和輸入裝置。"
	if not listening:
		_level = 0
	queue_redraw()


func _notice(message: String) -> void:
	_note.text = message
	_notice_timer.start(8.0)
	_sync()


func _clear_notice() -> void:
	_note.text = ""
	_sync()


func _meter(rms: float) -> void:
	# Quantize the meter so silence and tiny fluctuations avoid needless redraws.
	var value := clampi(roundi(rms * 35.0), 0, 4)
	if button_pressed and value != _level:
		_level = value
		queue_redraw()


func _draw() -> void:
	var ink := Color("#a7b4c0") if disabled else Color("#ecf3fc")
	if button_pressed:
		ink = Color("#74e2c9")
	var center := Vector2(17.0, size.y * 0.5)
	draw_arc(center + Vector2(0, -5), 3, PI, TAU, 12, ink, 1.7, true)
	draw_arc(center, 3, 0, PI, 12, ink, 1.7, true)
	for side in [-1, 1]:
		draw_line(center + Vector2(side * 3, -5), center + Vector2(side * 3, 0), ink, 1.7, true)
	draw_arc(center, 5.8, 0, PI, 16, ink, 1.7, true)
	draw_line(center + Vector2(0, 5.8), center + Vector2(0, 8.0), ink, 1.7, true)
	draw_line(center + Vector2(-3, 8), center + Vector2(3, 8), ink, 1.7, true)
	if _level > 0:
		draw_line(center + Vector2(0, 1), center + Vector2(0, 1 - _level * 1.5), ink, 2.5, true)

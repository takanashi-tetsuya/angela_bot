extends PanelContainer
## Inspect the running avatar and preview its catalog. Poll only while visible.

const LAYER_LABELS := {"base": "基礎", "upper": "上身", "head": "頭部"}
const ATTENTION_LABELS := {"user": "滑鼠", "target": "指定目標", "center": "正前方", "away": "回正"}
const REFRESH_SECONDS := 0.2

@onready var _choices: OptionButton = $Layout/Preview/Motion
@onready var _play: Button = $Layout/Preview/Play
@onready var _readout: Label = $Layout/Scroll/Readout
@onready var gaze_menu: MenuButton = $Layout/Header/Gaze

var _avatar
var _available := {}
var _time_left := 0.0
var _previewing := false
var _feedback := ""


func attach(avatar) -> void:
	_avatar = avatar
	$Layout/Header/Close.pressed.connect(hide)
	_play.pressed.connect(_play_selected)
	$Layout/Preview/Reset.pressed.connect(_end_preview)
	for label in ["跟隨滑鼠", "看向左上", "看向右上", "視線回正"]:
		gaze_menu.get_popup().add_item(label)
	gaze_menu.get_popup().id_pressed.connect(_look)
	visibility_changed.connect(_on_visibility_changed)
	set_process(visible)


func _on_visibility_changed() -> void:
	set_process(visible)
	if visible:
		_feedback = ""
		_refresh()
		_choices.grab_focus()
	else:
		_end_preview()


func _process(delta: float) -> void:
	_time_left -= delta
	if _time_left <= 0.0:
		_refresh()


func popup_visible() -> bool:
	return _choices.get_popup().visible or gaze_menu.get_popup().visible


func _end_preview() -> void:
	if _previewing:
		_avatar.preview_reset()
	_previewing = false
	_feedback = ""
	if visible:
		_refresh()


func _look(index: int) -> void:
	match index:
		0: _avatar.preview_attention("user")
		1: _avatar.preview_attention("target", Vector2(-0.65, -0.35))
		2: _avatar.preview_attention("target", Vector2(0.65, -0.35))
		3: _avatar.preview_attention("away")
	_previewing = true
	_refresh()


func _play_selected() -> void:
	var index := _choices.selected
	if index < 0 or _choices.is_item_disabled(index):
		return
	var motion_id := String(_choices.get_item_metadata(index))
	if _avatar.preview_motion(motion_id):
		_previewing = true
		_feedback = ""
	else:
		_feedback = "目前無法播放 %s，請查看狀態和冷卻。" % motion_id
	_refresh()


func _populate(available: Dictionary) -> void:
	if available == _available:
		return
	_available = available.duplicate(true)
	var selected_id = _choices.get_item_metadata(_choices.selected) if _choices.selected >= 0 else ""
	_choices.clear()
	for layer: String in LAYER_LABELS:
		for motion_id: String in available.get(layer, []):
			_choices.add_item("%s · %s" % [LAYER_LABELS[layer], motion_id])
			var index := _choices.item_count - 1
			_choices.set_item_metadata(index, motion_id)
			if motion_id == selected_id:
				_choices.select(index)


func _refresh() -> void:
	_time_left = REFRESH_SECONDS
	var state: Dictionary = _avatar.motion_snapshot()
	_populate(state.get("available", {}))
	_play.disabled = _choices.item_count == 0
	var weights: Dictionary = state.get("weights", {})
	var gestures: Dictionary = state.get("gestures", {})
	var base := String(state.get("base", "—"))
	var from := String(state.get("base_from", ""))
	if not from.is_empty() and from != base:
		base = "%s %.0f%% → %s" % [from, 100.0 * (1.0 - float(weights.get("base", 1.0))), base]
	var attention := String(state.get("attention", "user"))
	var lines := PackedStringArray()
	if not _feedback.is_empty():
		lines.append(_feedback)
	lines.append("行為　%s · %s" % [state.get("activity", "—"), state.get("action", "—")])
	lines.append("情緒　%s %.0f%%　　注意　%s" % [state.get("emotion", "—"),
			100.0 * float(state.get("intensity", 0.0)), ATTENTION_LABELS.get(attention, attention)])
	for layer: String in LAYER_LABELS:
		var clip := base if layer == "base" else String(gestures.get(layer, ""))
		if clip.is_empty():
			clip = "—"
		lines.append("%s　%s　%.0f%%" % [LAYER_LABELS[layer], clip, 100.0 * float(weights.get(layer, 0.0))])
	var cooling := PackedStringArray()
	var cooldowns: Dictionary = state.get("cooldowns", {})
	for motion_id in cooldowns:
		cooling.append("%s %.1f 秒" % [motion_id, cooldowns[motion_id]])
	lines.append("冷卻　%s" % ("無" if cooling.is_empty() else "、".join(cooling)))
	var pose: Dictionary = state.get("procedural", {})
	if pose.has_all(["head_deg", "eyes_deg"]):
		var head: Vector2 = pose.head_deg
		var eyes: Vector2 = pose.eyes_deg
		lines.append("水平／俯仰　頭 %.1f°／%.1f°　眼 %.1f°／%.1f°" % [head.x, head.y, eyes.x, eyes.y])
	if pose.has_all(["breath", "balance", "blink"]):
		lines.append("呼吸 %.2f　重心 %.2f　眨眼 %.0f%%" % [pose.breath, pose.balance, pose.blink * 100.0])
	var selection: Dictionary = state.get("selection", {})
	var scores := PackedStringArray()
	for id: String in selection.get("candidates", {}):
		scores.append("%s %.2f" % [id, selection.candidates[id].score])
	lines.append("候選評分　%s" % ("等待語意提示" if scores.is_empty() else "、".join(scores)))
	_readout.text = "\n".join(lines)

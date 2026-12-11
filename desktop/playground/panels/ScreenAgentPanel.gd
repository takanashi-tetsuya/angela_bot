extends ScrollContainer
## Replay redacted evidence and high-level decisions exported by the Python planner.
const PRESET := "res://playground/presets/screen-exploration.json"
const MAX_BYTES := 2 * 1024 * 1024
const EmbodiedSkills := preload("res://scripts/EmbodiedSkills.gd")
const DesktopMotion := preload("res://scripts/DesktopMotion.gd")
# Replay has no compositor. Place a virtual pet surface on the normalized monitor.
const PREVIEW_SURFACE := Rect2(0.36, 0.40, 0.28, 0.46)
const OBJECT_KINDS := ["chart", "code_editor", "document", "image", "panel"]
const SKILL_NAMES := ["observe", "approach", "turn_toward", "turn_back_to_camera", "crouch_and_examine", "point_at", "lean_forward", "return_to_idle"]
var _id_format := RegEx.create_from_string("^[0-9a-f]{32}$")
var _display_format := RegEx.create_from_string("^[a-zA-Z0-9_.:-]{1,80}$")
var _skills
var _avatar
var _canvas := ObjectMap.new()
var _body := VBoxContainer.new()
var _status := Label.new()
var _details := Label.new()
var _objects := Label.new()
var _choose := FileDialog.new()
var _frames: Array = []
var _at := 0
var _time := 0.0
var _playing := false
var _active_id := ""
var _until := 0.0


class ObjectMap extends Control:
	var objects := []
	var target := Vector2(-1,-1)

	func _draw() -> void:
		var font := get_theme_default_font()
		for obj: Dictionary in objects:
			var box: Array = obj.box
			var rect := Rect2(Vector2(box[0],box[1]) * size, Vector2(box[2]-box[0],box[3]-box[1]) * size)
			draw_rect(rect, Color(0.25,0.85,0.76,0.14))
			draw_rect(rect, Color("#67dcc5"), false, 2.0)
			draw_string(font, rect.position + Vector2(4,17), "%s　%.0f%%" % [obj.kind, 100 * float(obj.confidence)],
					HORIZONTAL_ALIGNMENT_LEFT, rect.size.x - 4, 14, Color.WHITE)
		if target.x >= 0:
			draw_circle(target * size, 8, Color("#ffcd75"), false, 2, true)


func bind(avatar, stage: Control) -> void:
	_avatar = avatar
	_skills = EmbodiedSkills.new()
	_skills.setup(avatar)
	horizontal_scroll_mode = SCROLL_MODE_DISABLED
	var margins := MarginContainer.new()
	for side in ["top","left","bottom","right"]:
		margins.add_theme_constant_override("margin_" + side, 12)
	margins.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	add_child(margins)
	margins.add_child(_body)
	_body.add_theme_constant_override("separation", 10)
	var tools := HBoxContainer.new()
	_body.add_child(tools)
	for entry in [["載入回放", _select_file], ["播放", play], ["暫停", pause], ["單步", step], ["重設", rewind]]:
		var button := Button.new()
		button.text = entry[0]
		button.pressed.connect(entry[1])
		tools.add_child(button)
	for label in [_status, _details, _objects]:
		label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
		_body.add_child(label)
	_choose.access = FileDialog.ACCESS_FILESYSTEM
	_choose.file_mode = FileDialog.FILE_MODE_OPEN_FILE
	_choose.filters = PackedStringArray(["*.json ; World / Planner replay"])
	_choose.file_selected.connect(load_replay)
	add_child(_choose)
	stage.add_child(_canvas)
	_canvas.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	_canvas.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_canvas.visible = is_visible_in_tree()
	visibility_changed.connect(func():
		_canvas.visible = is_visible_in_tree()
		if not _canvas.visible:
			rewind())
	set_process(false)
	if FileAccess.file_exists(PRESET):
		load_replay(PRESET)
	else:
		_status.text = "請載入由 services.perception.replay 匯出的 JSON。"


func _select_file() -> void:
	_choose.popup_centered_ratio(.7)


func _norm(value: Variant) -> bool:
	return (value is int or value is float) and is_finite(value) and value >= 0 and value <= 1


func _matches(value: Variant, pattern: RegEx) -> bool:
	return value is String and pattern.search(value) != null


func _valid(frame: Variant, previous: float) -> bool:
	if not frame is Dictionary or not frame.get("data") is Dictionary:
		return false
	var at: Variant = frame.get("at")
	if not (at is float or at is int) or not is_finite(at) or at < previous or at > 86400:
		return false
	var data: Dictionary = frame.data
	match frame.get("kind", ""):
		"objects":
			if not data.get("objects") is Array or data.objects.size() > 80 or not _matches(data.get("display"), _display_format):
				return false
			for obj in data.objects:
				if not obj is Dictionary or not obj.get("box") is Array or obj.box.size() != 4:
					return false
				if obj.get("kind") not in OBJECT_KINDS or not _matches(obj.get("id"), _id_format) or not _norm(obj.get("confidence")):
					return false
				for coord in obj.box:
					if not _norm(coord):
						return false
				if obj.box[0] >= obj.box[2] or obj.box[1] >= obj.box[3]:
					return false
		"skill":
			if data.get("skill") not in SKILL_NAMES or not _matches(data.get("id"), _id_format):
				return false
			var duration: Variant = data.get("duration")
			if not (duration is float or duration is int) or not is_finite(duration) or duration < .25 or duration > 180:
				return false
			if data.has("target"):
				var tgt = data.target
				if not tgt is Dictionary or not _norm(tgt.get("x")) or not _norm(tgt.get("y")) or not _matches(tgt.get("display"), _display_format):
					return false
				if DesktopMotion.project_fixations(tgt, PREVIEW_SURFACE).is_empty():
					return false
		"touch":
			return data.get("kind") in ["tap", "drag"] and data.get("reaction") in ["startled","shy","resist","curious"] and data.get("focused") is bool
		"speech":
			return data.get("intent") is String and not data.intent.is_empty() and data.intent.length() <= 64
		"cancel":
			return _matches(data.get("id"), _id_format)
		_:
			return false
	return true


func load_replay(path: String) -> bool:
	var file := FileAccess.open(path, FileAccess.READ)
	if file == null or file.get_length() > MAX_BYTES:
		_status.text = "無法開啟回放，檔案上限為 2 MiB。"
		return false
	var document = JSON.parse_string(file.get_as_text())
	if not document is Dictionary or document.get("version") != 1 or not document.get("frames") is Array:
		_status.text = "無法讀取 v1 World / Planner 回放。"
		return false
	if document.frames.is_empty() or document.frames.size() > 2048:
		_status.text = "回放需要 1 至 2048 筆事件。"
		return false
	var previous := 0.0
	for i in document.frames.size():
		var frame = document.frames[i]
		if not _valid(frame, previous):
			_status.text = "第 %d 筆事件格式或時間無效。" % (i + 1)
			return false
		previous = frame.at
	_frames = document.frames
	rewind()
	_status.text = "%s　%d 筆事件" % [path.get_file(), _frames.size()]
	return true


func _end_skill(reset_heading := true) -> void:
	if not _active_id.is_empty() or reset_heading:
		_skills.end(reset_heading)
		_active_id = ""
	_until = 0


func rewind() -> void:
	pause()
	_end_skill()
	_at = 0
	_time = 0
	_details.text = ""
	_objects.text = ""
	_canvas.objects.clear()
	_canvas.target = Vector2(-1,-1)
	_canvas.queue_redraw()


func pause() -> void:
	_playing = false
	set_process(false)


func play() -> void:
	if _frames.is_empty():
		return
	if _at >= _frames.size() and _active_id.is_empty():
		rewind()
	if _at == 0:
		_avatar.preview_reset()
	_playing = true
	set_process(true)


func step() -> void:
	pause()
	if _at >= _frames.size():
		_end_skill()
		return
	if _at == 0:
		_avatar.preview_reset()
	_advance_to(_frames[_at].at)
	_apply(_frames[_at])
	_at += 1


func _advance_to(next: float) -> void:
	_skills.update_target(next - _time)
	_time = next
	if not _active_id.is_empty() and _time >= _until:
		_end_skill(false)


func _process(delta: float) -> void:
	var end := _time + delta
	while _at < _frames.size() and _frames[_at].at <= end:
		_advance_to(_frames[_at].at)
		_apply(_frames[_at])
		_at += 1
	_advance_to(end)
	if _at == _frames.size() and _active_id.is_empty():
		pause()


func _apply(frame: Dictionary) -> void:
	var data: Dictionary = frame.data
	var description := ""
	match frame.kind:
		"objects":
			_canvas.objects = data.objects.duplicate(true)
			var items := PackedStringArray()
			for obj in data.objects:
				items.append("%s　%s　%.0f%%" % [obj.id, obj.kind, obj.confidence * 100])
			_objects.text = "\n".join(items)
			description = "%s　%d 個物件" % [data.display, items.size()]
		"skill":
			_end_skill(false)
			var directions := PackedVector2Array([Vector2.ZERO])
			_canvas.target = Vector2(-1,-1)
			if data.has("target"):
				_canvas.target = Vector2(data.target.x, data.target.y)
				directions = DesktopMotion.project_fixations(data.target, PREVIEW_SURFACE)
			if data.skill == "approach":
				_skills.track_approach(directions[0])
				_active_id = data.id
				_until = frame.at + data.duration
				description = "%s　目標已標出，桌面位移需 KWin 回執。" % data.skill
			elif _skills.begin(data.skill, directions):
				_active_id = data.id
				_until = frame.at + data.duration
				description = "%s　%.1f 秒" % [data.skill, data.duration]
			else:
				description = "%s　角色無可用動作" % data.skill
		"touch":
			_end_skill()
			description = "%s　%s" % [data.kind, data.reaction]
			if _skills.react(data.reaction, data.kind):
				_active_id = "touch"
				_until = frame.at + 1.5
			else:
				description += "　角色無可用動作"
		"speech":
			description = "發言意圖　" + data.intent
		"cancel":
			if _active_id == data.id:
				_end_skill()
				_canvas.target = Vector2(-1,-1)
			description = "取消　" + data.id
	_details.text = "%.2f s　%s" % [frame.at, description]
	_canvas.queue_redraw()

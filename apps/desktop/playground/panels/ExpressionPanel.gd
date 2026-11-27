extends ScrollContainer
## Inspector for the production ExpressionController on the currently loaded rig.

const Behavior = preload("res://scripts/AvatarBehaviorBridge.gd")
const MOOD_NAMES := {"neutral": "自然", "happy": "開心", "sad": "悲傷", "angry": "生氣",
		"surprised": "驚訝", "confused": "困惑", "curious": "好奇", "relaxed": "放鬆",
		"soft": "輕聲", "excited": "振奮"}

var avatar
var _shapes: Array[Dictionary] = []
@onready var mood: OptionButton = %Mood
@onready var intensity: HSlider = %Intensity
@onready var shape: OptionButton = %Shape
@onready var override_toggle: CheckBox = %Override
@onready var raw_weight: HSlider = %RawWeight


func _ready() -> void:
	mood.item_selected.connect(_select_mood)
	intensity.value_changed.connect(_change_intensity)
	shape.item_selected.connect(func(_index): _show_shape())
	override_toggle.toggled.connect(_toggle_override)
	raw_weight.value_changed.connect(_change_weight)
	%Clear.pressed.connect(_clear_overrides)
	%MaterialControl.item_selected.connect(func(_index): _show_material())
	%MaterialOverride.toggled.connect(_material_override)
	%MaterialWeight.value_changed.connect(_material_weight)
	set_process(false)


func bind(rig) -> void:
	avatar = rig
	mood.clear()
	shape.clear()
	_shapes.clear()
	for feeling in Behavior.EMOTIONS:
		var key: String = avatar.face.expression_binding(feeling)
		var label: String = "%s · %s" % [MOOD_NAMES[feeling], feeling.capitalize()]
		if key.is_empty():
			label += "（缺少形變）"
		elif key != feeling:
			label += "（借用%s）" % MOOD_NAMES[key]
		mood.add_item(label)
		var i := mood.item_count - 1
		mood.set_item_metadata(i, feeling)
		mood.set_item_disabled(i, key.is_empty())
		if feeling == avatar.behavior.emotion and not key.is_empty():
			mood.select(i)

	if avatar.face.model:
		for mesh: MeshInstance3D in avatar.face.model.meshes:
			for i in mesh.get_blend_shape_count():
				var label: String = mesh.mesh.get_blend_shape_name(i)
				shape.add_item(label)
				shape.set_item_tooltip(shape.item_count - 1, "%s / %s" % [mesh.name, label])
				_shapes.append({"mesh": mesh, "index": i})
	if _shapes.is_empty():
		shape.add_item("模型沒有 Blend Shape")
	shape.disabled = _shapes.is_empty()
	%ShapeCount.text = str(_shapes.size())
	intensity.editable = mood.get_item_metadata(mood.selected) != "neutral"
	intensity.set_value_no_signal(avatar.behavior.intensity if intensity.editable else 0.75)
	%IntensityValue.text = "%.2f" % intensity.value if intensity.editable else "—"
	_show_shape()
	var appearance = avatar.model.pmx_materials
	%Materials.visible = appearance != null
	%MaterialControl.clear()
	if appearance:
		for control in appearance.controls:
			%MaterialControl.add_item(control)
		_show_material()
	set_process(not _shapes.is_empty())


func _select_mood(_index: int) -> void:
	var feeling: String = mood.get_item_metadata(mood.selected)
	intensity.editable = feeling != "neutral"
	_change_intensity(intensity.value)


func _change_intensity(strength: float) -> void:
	var feeling: String = mood.get_item_metadata(mood.selected)
	%IntensityValue.text = "%.2f" % strength if intensity.editable else "—"
	var context = avatar.behavior
	avatar.handle_event("avatar.behavior", {
		"activity": context.activity, "emotion": feeling, "intensity": strength if intensity.editable else 0.0,
		"attention": context.attention, "gesture_intensity": context.gesture_intensity,
	})


func _process(_delta: float) -> void:
	if is_visible_in_tree() and %Materials.visible and not %MaterialOverride.button_pressed:
		_show_material()
	# Inspect animated eyelid/viseme weights without taking over the channel.
	if is_visible_in_tree() and not override_toggle.button_pressed and not _shapes.is_empty():
		var target := _shapes[shape.selected]
		_display_weight(target.mesh.get_blend_shape_value(target.index))


func _show_shape() -> void:
	override_toggle.disabled = _shapes.is_empty()
	var is_locked := false
	if not _shapes.is_empty():
		var target := _shapes[shape.selected]
		var weight: float = avatar.face.shape_override(target.mesh, target.index)
		is_locked = weight >= 0.0
		shape.tooltip_text = shape.get_item_tooltip(shape.selected)
		%MeshName.text = "網格 · %s" % target.mesh.name
		_display_weight(weight if is_locked else target.mesh.get_blend_shape_value(target.index))
	else:
		%MeshName.text = ""
		_display_weight(0.0)
	override_toggle.set_pressed_no_signal(is_locked)
	raw_weight.editable = is_locked
	_update_clear_button()


func _display_weight(weight: float) -> void:
	raw_weight.set_value_no_signal(weight)
	%RawValue.text = "%.2f" % weight


func _toggle_override(enabled: bool) -> void:
	var target := _shapes[shape.selected]
	if enabled:
		avatar.face.set_shape_override(target.mesh, target.index, raw_weight.value)
	else:
		avatar.face.clear_shape_override(target.mesh, target.index)
	_show_shape()


func _change_weight(weight: float) -> void:
	var target := _shapes[shape.selected]
	if avatar.face.set_shape_override(target.mesh, target.index, weight):
		_display_weight(weight)
		_update_clear_button()


func _update_clear_button() -> void:
	var count: int = avatar.face.override_count()
	%Clear.disabled = count == 0
	%Clear.text = "清除臉部手動權重" if count == 0 else "清除臉部手動權重（%d）" % count


func _clear_overrides() -> void:
	avatar.face.clear_shape_overrides()
	_show_shape()


func _show_material() -> void:
	var appearance = avatar.model.pmx_materials
	var control: String = %MaterialControl.get_item_text(%MaterialControl.selected)
	var manual: bool = appearance.has_override(control)
	%MaterialOverride.set_pressed_no_signal(manual)
	%MaterialWeight.editable = manual
	%MaterialWeight.set_value_no_signal(appearance.weight(control))


func _material_override(enabled: bool) -> void:
	var control: String = %MaterialControl.get_item_text(%MaterialControl.selected)
	avatar.model.pmx_materials.set_override(control, %MaterialWeight.value if enabled else -1.0)
	_show_material()


func _material_weight(value: float) -> void:
	if %MaterialOverride.button_pressed:
		var control: String = %MaterialControl.get_item_text(%MaterialControl.selected)
		avatar.model.pmx_materials.set_override(control, value)

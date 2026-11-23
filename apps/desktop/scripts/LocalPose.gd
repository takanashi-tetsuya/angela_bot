extends SkeletonModifier3D
## Apply procedural offsets to this frame's composed pose before hair simulation.

const ProceduralMotion = preload("res://scripts/ProceduralMotion.gd")
const SecondaryMotion = preload("res://scripts/SecondaryMotion.gd")

var model
var dynamics := ProceduralMotion.new()
var gaze: Vector2:
	get: return dynamics.gaze
var clock := 0.0
var target_gaze := Vector2.ZERO
var head_layer_weight := 0.0
var action := "idle"
var suit_lights
var _stride := 0.0
var _panel := 0.0
var _rest_axes := {}
var _springs: SpringBoneSimulator3D
var _fallback_hair: Array[int] = []


func _ready() -> void:
	# Skeleton modifiers execute in sibling order. Add the simulator after this modifier.
	call_deferred("_install_springs")


func _install_springs() -> void:
	if model == null or not is_inside_tree():
		return
	_springs = SecondaryMotion.install(model)
	_fallback_hair.assign(model.hair.filter(func(i): return not model.spring_bones.has(i)))
	if _springs:
		_springs.active = active


func set_motion_active(enabled: bool) -> void:
	active = enabled
	set_process(enabled)
	if _springs:
		_springs.active = enabled
		if enabled:
			_springs.reset()


func set_context(activity: String, emotion: String, intensity: float) -> void:
	dynamics.set_context(activity, emotion, intensity)


func set_gaze_attention(mode: String, target := Vector2.ZERO) -> void:
	dynamics.set_attention(mode, target)


func debug_state() -> Dictionary:
	return {"attention": dynamics.attention, "head_deg": dynamics.head_degrees,
			"eyes_deg": dynamics.eye_degrees, "breath": dynamics.breath, "balance": dynamics.balance,
			"spring_chains": _springs.setting_count if _springs else 0}


func _process(delta: float) -> void:
	clock += delta
	dynamics.advance(delta, target_gaze, action, head_layer_weight)
	var blend := 1.0 - exp(-delta * 4.0)
	_stride = lerpf(_stride, 1.0 if action == "walk" else 0.0, blend)
	_panel = lerpf(_panel, 1.0 if action in ["work", "remind"] else 0.0, blend)
	if suit_lights:
		suit_lights.update(clock, _panel)


func _process_modification() -> void:
	if model == null:
		return
	var breath := dynamics.breath
	var balance := dynamics.balance
	_tilt("chest", Vector3(breath * 1.15, 0, 0))
	_tilt("hips", Vector3(0, balance * 1.1, balance * 1.6))
	_tilt("spine", Vector3(0, -balance * 0.7, -balance))
	_tilt("leftShoulder", Vector3(breath * 0.45, 0, -balance * 0.5))
	_tilt("rightShoulder", Vector3(breath * 0.45, 0, balance * 0.5))
	_tilt("head", Vector3(dynamics.head_degrees.y, dynamics.head_degrees.x, 0))
	for eye in ["leftEye", "rightEye"]:
		_tilt(eye, Vector3(dynamics.eye_degrees.y, dynamics.eye_degrees.x, 0))
	# Single accessory bones without authored spring chains retain a bounded sway.
	for i in _fallback_hair.size():
		_rotate(_fallback_hair[i], Vector3(0, 0, sin(clock * 1.9 + i * 0.32) * 1.2 + gaze.x * 1.4))
	for index: int in model.garment_bones:
		if not model.spring_bones.has(index):
			_rotate(index, Vector3(1.6 * breath + 5 * _stride, 0, 2 * balance + 4 * _stride * sin(clock * TAU / 0.95)))
	for index: int in model.equipment_hinges:
		_rotate(index, Vector3(0, -22.0 * _panel, 4.0 * _panel))


func _tilt(role: String, degrees: Vector3) -> void:
	if model.bones.has(role):
		_rotate(model.bones[role], degrees)


func _rotate(index: int, degrees: Vector3) -> void:
	var rig: Skeleton3D = model.skeleton
	if not _rest_axes.has(index):
		_rest_axes[index] = rig.get_bone_global_rest(index).basis.get_rotation_quaternion()
	var axes: Quaternion = _rest_axes[index]
	var offset := Quaternion.from_euler(degrees * PI / 180.0)
	rig.set_bone_pose_rotation(index, (rig.get_bone_pose_rotation(index) * axes.inverse() * offset * axes).normalized())

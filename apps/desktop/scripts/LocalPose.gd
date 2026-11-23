extends SkeletonModifier3D
## Add secondary movement to the current AnimationTree pose, in anatomical axes.

var model
var gaze := Vector2.ZERO
var clock := 0.0
var target_gaze := Vector2.ZERO
var action := "idle"
var suit_lights
var _stride := 0.0
var _panel := 0.0
var _rest_axes := {}


func _process(delta: float) -> void:
	clock += delta
	gaze = gaze.lerp(target_gaze, 1.0 - exp(-delta * 6.0))
	var blend := 1.0 - exp(-delta * 4.0)
	_stride = lerpf(_stride, 1.0 if action == "walk" else 0.0, blend)
	_panel = lerpf(_panel, 1.0 if action in ["work", "remind"] else 0.0, blend)
	if suit_lights:
		suit_lights.update(clock, _panel)


func _process_modification() -> void:
	if model == null:
		return
	var breath := sin(clock * 1.75)
	var balance := sin(clock * 0.41)
	_tilt("chest", Vector3(breath * 1.4, 0, 0))
	_tilt("hips", Vector3(0, balance * 1.3, balance * 1.6))
	_tilt("spine", Vector3(0, -balance * 0.8, sin(clock * 0.9) * 0.8 - balance))
	_tilt("leftShoulder", Vector3(breath * 0.7, 0, -balance))
	_tilt("rightShoulder", Vector3(breath * 0.7, 0, balance))
	_tilt("rightHand", Vector3(-5 * _panel, 11 * _panel, 0))
	_tilt("head", Vector3(gaze.y * 6, gaze.x * 10 + sin(clock * 0.7) * 2, 0))
	for eye in ["leftEye", "rightEye"]:
		_tilt(eye, Vector3(gaze.y * 9, gaze.x * 13, 0))
	for i in model.hair.size():
		var index: int = model.hair[i]
		_rotate(index, Vector3(0, 0, sin(clock * 1.9 + i * 0.32) * 1.7 + gaze.x * 1.8))
	for index: int in model.garment_bones:
		_rotate(index, Vector3(2 * breath + 5 * _stride, 0, 2 * balance + 4 * _stride * sin(clock * TAU / 0.95)))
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

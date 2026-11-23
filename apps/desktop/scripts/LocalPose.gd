extends SkeletonModifier3D
## Add breathing, gaze and secondary hair movement after the AnimationTree pose.

var model
var gaze := Vector2.ZERO
var clock := 0.0
var target_gaze := Vector2.ZERO


func _process(delta: float) -> void:
	clock += delta
	gaze = gaze.lerp(target_gaze, 1.0 - exp(-delta * 6.0))


func _process_modification() -> void:
	if model == null:
		return
	var breath := sin(clock * 1.75)
	_tilt("chest", Vector3(breath * 1.4, 0, 0))
	_tilt("spine", Vector3(0, 0, sin(clock * 0.9) * 0.8))
	_tilt("head", Vector3(gaze.y * 6, gaze.x * 10 + sin(clock * 0.7) * 2, 0))
	for eye in ["leftEye", "rightEye"]:
		_tilt(eye, Vector3(gaze.y * 9, gaze.x * 13, 0))
	for i in model.hair.size():
		var index: int = model.hair[i]
		_rotate(index, Vector3(0, 0, sin(clock * 1.9 + i * 0.32) * 1.7 + gaze.x * 1.8))


func _tilt(role: String, degrees: Vector3) -> void:
	if model.bones.has(role):
		_rotate(model.bones[role], degrees)


func _rotate(index: int, degrees: Vector3) -> void:
	var rig: Skeleton3D = model.skeleton
	var axes := rig.get_bone_global_rest(index).basis.get_rotation_quaternion()
	var offset := Quaternion.from_euler(degrees * PI / 180.0)
	rig.set_bone_pose_rotation(index, (rig.get_bone_pose_rotation(index) * axes.inverse() * offset * axes).normalized())

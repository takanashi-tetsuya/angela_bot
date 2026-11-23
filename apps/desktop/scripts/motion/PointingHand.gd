extends RefCounted
## Optional VRM hand articulation. Uses measured index and knuckle directions, retaining
## the wrist's native twist and the authored index pose.

var weight := 0.0
var ray_error_deg := 0.0
var _index_start := -1
var _index_end := -1
var _curl_joints: Array[Dictionary] = []
var _offset := Vector3.ZERO
var _velocity := Vector3.ZERO
const FLEX_DEG := {"Proximal":60.0, "Intermediate":75.0, "Distal":28.0}

func setup(model) -> void:
	var fingers: Dictionary = model.finger_bones
	if (not model.bones.has_all(["rightUpperArm","rightHand"])
			or not fingers.has_all(["rightIndexProximal","rightIndexDistal"])):
		return
	_index_start = fingers.rightIndexProximal
	_index_end = fingers.rightIndexDistal
	if not fingers.has("rightLittleProximal"):
		return
	var rig: Skeleton3D = model.skeleton
	var radial_axis := (rig.get_bone_global_rest(_index_start).origin
			- rig.get_bone_global_rest(fingers.rightLittleProximal).origin).normalized()
	if radial_axis.length_squared() < 0.9:
		return
	for digit in ["Middle","Ring","Little"]:
		for joint in ["Proximal","Intermediate","Distal"]:
			var role := "right%s%s" % [digit, joint]
			if fingers.has(role):
				var bone: int = fingers[role]
				var rest := rig.get_bone_global_rest(bone).basis.get_rotation_quaternion()
				_curl_joints.append({"bone":bone, "axis":rest.inverse() * radial_axis,
						"radians":deg_to_rad(FLEX_DEG[joint])})

func reset() -> void:
	weight = 0.0
	ray_error_deg = 0.0
	_offset = Vector3.ZERO
	_velocity = Vector3.ZERO

func apply(model, strength: float, target: Vector3, dt: float) -> void:
	if _index_start < 0:
		return
	weight = lerpf(weight, strength, 1.0 - exp(-7.0 * dt))
	if (weight < 0.0001 and _offset.length_squared() < 0.00000001) or not target.is_finite():
		reset()
		return
	var rig: Skeleton3D = model.skeleton
	var wrist: int = model.bones.rightHand
	var shoulder := rig.get_bone_global_pose(model.bones.rightUpperArm).origin
	var goal := (target - shoulder).normalized()
	var start := rig.get_bone_global_pose(_index_start).origin
	var ray := (rig.get_bone_global_pose(_index_end).origin - start).normalized()
	if minf(ray.length_squared(), goal.length_squared()) < 0.9:
		return
	var orientation := rig.get_bone_global_pose(wrist).basis.get_rotation_quaternion()
	var desired := Vector3.ZERO
	if strength > 0.0001:
		var swing := Quaternion(ray, goal)
		var angle := minf(swing.get_angle(), deg_to_rad(34.0))
		if angle > 0.00001:
			desired = orientation.inverse() * swing.get_axis() * angle * strength
	# Retain the correction in wrist-local tangent space on interruption. Re-solving
	# a fading global swing from a rapidly redirecting forearm can flip the swing axis.
	# Limit both derivatives, including at a lower idle render rate.
	var remaining := dt
	while remaining > 0.00001:
		var step := minf(remaining, 1.0 / 120.0)
		var acceleration := ((desired - _offset) * 625.0 - _velocity * 50.0).limit_length(24.0)
		_velocity = (_velocity + acceleration * step).limit_length(3.0)
		_offset = (_offset + _velocity * step).limit_length(deg_to_rad(34.0))
		remaining -= step
	var length := _offset.length()
	var correction := Quaternion(_offset / length, length) if length > 0.000001 else Quaternion.IDENTITY
	rig.set_bone_pose_rotation(wrist, (rig.get_bone_pose_rotation(wrist) * correction).normalized())
	var global_correction := orientation * correction * orientation.inverse()
	ray_error_deg = rad_to_deg((global_correction * ray).angle_to(goal))
	for joint in _curl_joints:
		var rotation := rig.get_bone_pose_rotation(joint.bone)
		rig.set_bone_pose_rotation(joint.bone, (rotation * Quaternion(joint.axis, joint.radians * weight)).normalized())

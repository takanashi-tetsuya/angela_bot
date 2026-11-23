extends RefCounted
## Distribute a reaching intention over an animated body. All targets are in skeleton space.
## Bounded first-order responses preserve anticipation (eyes, head, trunk, then hand).

var weight := 0.0
var arm_weight := 0.0
var turn := Vector2.ZERO
var target := Vector3.INF
var _mood := Vector2.ZERO
var _reach := 0.0

func update(model, reach: float, point: Vector3, gaze: Vector2, feeling: String, strength: float, dt: float) -> void:
	var rig: Skeleton3D = model.skeleton
	var roles: Dictionary = model.bones
	if _reach <= 0.0:
		var a := rig.get_bone_global_rest(roles.hips).origin
		var b := rig.get_bone_global_rest(roles.head).origin
		_reach = maxf(a.distance_to(b), 0.05)
		if roles.has_all(["rightUpperArm", "rightLowerArm", "rightHand"]):
			var upper := rig.get_bone_global_rest(roles.rightUpperArm).origin
			var elbow := rig.get_bone_global_rest(roles.rightLowerArm).origin
			var wrist := rig.get_bone_global_rest(roles.rightHand).origin
			_reach = maxf(upper.distance_to(elbow) + elbow.distance_to(wrist), 0.05)
	var origin := rig.get_bone_global_pose(roles.get("rightUpperArm", roles.head)).origin
	if not point.is_finite():
		# A screen location defines a ray rather than a depth. Put a reachable target
		# on that ray, in front of the shoulder, leaving clearance over the breastplate.
		point = origin + Vector3(gaze.x * 0.72, -gaze.y * 0.68 + 0.15, 0.75).normalized() * _reach * 0.94
	target = point
	var direction := (point - origin).normalized()
	var chest: int = roles.get("chest", roles.get("spine", roles.hips))
	var rest := rig.get_bone_global_rest(chest).basis.get_rotation_quaternion()
	var performed := rig.get_bone_global_pose(chest).basis.get_rotation_quaternion()
	var facing := (performed * rest.inverse()) * Vector3.BACK
	var yaw := wrapf(atan2(direction.x, direction.z) - atan2(facing.x, facing.z), -PI, PI)
	var desired := Vector2(clampf(rad_to_deg(yaw) * 0.32, -16.0, 16.0),
			clampf(rad_to_deg(asin(clampf(direction.y, -1.0, 1.0))) * 0.18, -6.0, 6.0))
	weight = lerpf(weight, reach, 1.0 - exp(-dt * 10.0))
	arm_weight = lerpf(arm_weight, reach, 1.0 - exp(-dt * 7.0))
	turn = turn.lerp(desired * weight, 1.0 - exp(-dt * 9.0))
	var mood_goal := Vector2.ZERO
	match feeling:
		"angry": mood_goal = Vector2(3.3, 1.2)
		"surprised": mood_goal = Vector2(-3.5, 2.8)
		"sad", "tired": mood_goal = Vector2(2.4, -1.2)
	_mood = _mood.lerp(mood_goal * strength, 1.0 - exp(-dt * 3.2))

func apply(pose) -> void:
	# Additive corrections retain authored joint twist. Keep the authored right arm
	# for the subsequent wrist IK pass and use the unoccupied arm for counterbalance.
	pose._tilt("hips", Vector3(0, turn.x * -0.14, turn.x * 0.08))
	pose._tilt("spine", Vector3(-turn.y * 0.35 + _mood.x * 0.40, turn.x * 0.34, 0))
	pose._tilt("chest", Vector3(-turn.y * 0.65 + _mood.x * 0.60, turn.x * 0.48, 0))
	pose._tilt("rightShoulder", Vector3(-turn.y * 0.25, turn.x * 0.22, _mood.y))
	pose._tilt("leftShoulder", Vector3(0, -turn.x * 0.08, -_mood.y))
	if absf(turn.x) > 0.01 and not pose.role_is_occupied("leftUpperArm"):
		pose._tilt("leftUpperArm", Vector3(turn.x * 0.12, 0, -absf(turn.x) * 0.10))

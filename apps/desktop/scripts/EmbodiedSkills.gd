extends RefCounted
## Actual avatar performance. The caller resolves monitor identity and owns the duration.

var avatar
var active := ""
var gesture := ""
var _reacting := false
var _fixations := PackedVector2Array()
var _fixation := 0
var _dwell := 0.0


func setup(value) -> void:
	avatar = value


func available() -> Array[String]:
	var result: Array[String] = []
	if not avatar or not avatar.model or not avatar.local_pose or not avatar.motion.playback:
		return result
	result.assign(["turn_toward", "turn_back_to_camera", "return_to_idle"])
	var bones: Dictionary = avatar.model.bones
	if bones.has("head"):
		result.append("observe")
	if bones.has("spine") and avatar.motion.has_base("lean_examine"):
		result.append("lean_forward")
	if bones.has_all(["hips", "leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg"]) and avatar.motion.has_base("examine_crouch"):
		result.append("crouch_and_examine")
	if bones.has_all(["head", "hips", "rightUpperArm", "rightLowerArm"]) and avatar.motion.catalog.entries.has("point"):
		result.append("point_at")
	return result


func begin(skill: String, directions: PackedVector2Array) -> bool:
	if directions.is_empty() or skill not in available():
		return false
	for direction in directions:
		if not direction.is_finite():
			return false
	end(false)
	_fixations = directions
	_fixation = 0
	_dwell = 0.85
	var look := directions[0]
	active = skill
	match skill:
		"return_to_idle", "turn_back_to_camera":
			avatar.skill_yaw = 0.0
			avatar.set_autonomous_attention("user")
		"turn_toward", "crouch_and_examine":
			# The screen lies behind a camera-facing pet. Leave a three-quarter
			# profile for lateral targets, and show the back for central targets.
			avatar.skill_yaw = rad_to_deg(atan2(look.x * 0.8, -1.0))
			if skill == "crouch_and_examine":
				avatar.set_autonomous_base("examine_crouch")
		"lean_forward":
			avatar.set_autonomous_base("lean_examine")
		"point_at":
			if not avatar.motion.redirect_gesture("point"):
				end()
				return false
			gesture = "point"
	update_target(0.0)
	return true


func track_approach(direction: Vector2) -> void:
	# The gait and its completion receipt belong to the compositor bridge.
	if not avatar.model.bones.has("head"):
		return
	active = "approach"
	_fixations = PackedVector2Array([direction])
	_fixation = 0
	update_target(0.0)


func update_target(delta: float) -> void:
	if active not in ["approach", "turn_toward", "crouch_and_examine", "lean_forward", "observe", "point_at"]:
		return
	if active in ["observe", "crouch_and_examine", "lean_forward"] and _fixation + 1 < _fixations.size():
		_dwell -= delta
		while _dwell <= 0 and _fixation + 1 < _fixations.size():
			var previous := _fixations[_fixation]
			_fixation += 1
			_dwell += 1.05 + previous.distance_to(_fixations[_fixation]) * 0.7
	var look := _fixations[_fixation]
	# Convert the screen bearing to the body's current frame throughout a turn.
	var yaw := deg_to_rad(float(avatar.motion.desktop_gait.yaw))
	var horizontal := look.x * cos(yaw) + 0.8 * sin(yaw)
	avatar.set_autonomous_attention("target", Vector2(horizontal, look.y).limit_length())
	if active != "point_at":
		return
	var rig: Skeleton3D = avatar.model.skeleton
	var shoulder := rig.get_bone_global_rest(avatar.model.bones.rightUpperArm).origin
	var head := rig.get_bone_global_rest(avatar.model.bones.head).origin
	var hip := rig.get_bone_global_rest(avatar.model.bones.hips).origin
	var ray := rig.global_transform.basis.inverse() * Vector3(look.x, -look.y, -0.4)
	avatar.local_pose.set_reach_target(shoulder + ray.normalized() * head.distance_to(hip) * 0.68)


func react(reaction: String, kind: String) -> bool:
	if not avatar or not avatar.model or kind not in ["tap", "drag"] or reaction not in ["startled", "shy", "resist", "curious"]:
		return false
	end()
	_reacting = true
	var emotion: String = {"startled":"surprised", "shy":"happy", "resist":"confused", "curious":"curious"}[reaction]
	var pose: String = {"startled":"shrug", "shy":"look_down", "resist":"fold_arms", "curious":"tilt"}[reaction]
	if avatar.motion.redirect_gesture(pose):
		gesture = pose
	avatar.set_autonomous_attention("user" if reaction != "shy" else "away")
	# Updating attention refreshes expression from the normal shared context.
	avatar.face.set_context("idle", emotion, 0.90 if reaction == "startled" else 0.62)
	return true


func settled() -> bool:
	if active in ["turn_toward", "turn_back_to_camera", "crouch_and_examine", "return_to_idle"]:
		var difference := angle_difference(deg_to_rad(avatar.motion.desktop_gait.yaw), deg_to_rad(avatar.skill_yaw))
		return absf(difference) < deg_to_rad(3.0)
	if active == "point_at" and not gesture.is_empty():
		return avatar.motion.composer.lanes.upper.playing != gesture
	return true


func end(reset_heading := true) -> void:
	if not avatar or not avatar.model:
		return
	if gesture != "":
		avatar.motion.cancel_gesture(gesture)
		gesture = ""
	if active == "point_at":
		avatar.local_pose.set_reach_target(Vector3.INF)
	if active in ["crouch_and_examine", "lean_forward"]:
		avatar.set_autonomous_base("")
	if not active.is_empty() or _reacting:
		avatar.set_autonomous_attention("")
	if reset_heading:
		avatar.skill_yaw = 0.0
	active = ""
	_fixations = PackedVector2Array()
	_reacting = false

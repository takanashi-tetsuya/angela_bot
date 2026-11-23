extends SceneTree
## Exercise the same post-mixer constraint solver as the desktop on actual imported rigs.
const Model = preload("res://scripts/AvatarModel.gd")
const ContactIK = preload("res://scripts/motion/ContactIK.gd")
const Body = preload("res://scripts/motion/FullBodyCoordinator.gd")
const Dynamics = preload("res://scripts/ProceduralMotion.gd")

func _initialize() -> void:
	call_deferred("_run")

func _run() -> void:
	var model = Model.new()
	assert(model.load_file(OS.get_environment("ANGELA_BODY_RIG")))
	root.add_child(model.scene)
	var endpoints := []
	for fps in [30, 60, 144]:
		endpoints.append(_exercise(model, fps))
	assert(endpoints[0].distance_to(endpoints[2]) < 0.002)
	await _exercise_desktop()
	if model.finger_bones.has("rightIndexDistal"):
		await _check_pointing_hand()
	print("Body coordination passed ", JSON.stringify(endpoints.map(func(p): return [p.x, p.y, p.z])))
	quit()

func _exercise(model, fps: int) -> Vector3:
	var rig: Skeleton3D = model.skeleton
	rig.reset_bone_poses()
	var dt := 1.0 / fps
	var solver = ContactIK.new()
	solver.setup(model)
	var body = Body.new()
	var idle = Dynamics.new()
	idle.reset_seed(314)
	var goal := Vector3(-0.30, 1.15, 0.36)
	var arm: Dictionary = solver.chains.get("rightHand", {})
	if not arm.is_empty():
		var shoulder := rig.get_bone_global_pose(arm.upper).origin
		goal = shoulder + Vector3(-0.30, -0.32, 0.72).normalized() * float(arm.length) * 0.80
	for i in fps:
		body.update(model, 1.0, goal, Vector2.RIGHT, "neutral", 0.0, dt)
		idle.advance(dt, Vector2.RIGHT, "idle", 0.0)
	assert(body.turn.x < -0.1 and body.turn.length() < 19.0)
	assert(body.arm_weight > 0.99 and body.weight >= body.arm_weight)
	assert(idle.head_degrees.x > 10.0 and idle.eye_degrees.x >= 0.0)
	if arm.is_empty():
		# The public T-pose GLB has an elbow and knee but no wrist/ankle end joints.
		solver.solve(model, ["leftFoot", "rightFoot"], goal, 1.0, dt)
		assert(solver.contacts.is_empty() and solver.diagnostics.arm_weight == 0.0)
		return Vector3(body.turn.x, body.turn.y, 0.0)

	var hip: int = model.bones.hips
	var hip_neutral := rig.get_bone_pose_position(hip)
	var foot: int = model.bones.rightFoot
	var planted := rig.get_bone_global_pose(foot).origin
	var foot_rotation := rig.get_bone_global_pose(foot).basis.get_rotation_quaternion()
	var largest_unlocked := 0.0
	var largest_locked := 0.0
	for i in fps * 2:
		rig.reset_bone_poses()
		var sway := sin(PI * i / fps)
		rig.set_bone_pose_position(hip, hip_neutral + Vector3(sway * 0.035, 0.008 * sway, 0))
		var free_foot := rig.get_bone_global_pose(foot).origin
		solver.solve(model, ["leftFoot", "rightFoot"], goal, body.arm_weight, dt)
		if i > fps / 4:
			largest_unlocked = maxf(largest_unlocked, free_foot.distance_to(planted))
			largest_locked = maxf(largest_locked, rig.get_bone_global_pose(foot).origin.distance_to(planted))
	assert(largest_unlocked > 0.03 and largest_locked < 0.005,
			"feet: %f unlocked, %f locked" % [largest_unlocked, largest_locked])
	assert(foot_rotation.angle_to(rig.get_bone_global_pose(foot).basis.get_rotation_quaternion()) < 0.003)
	assert(solver.diagnostics.arm_error_m < 0.006, str(solver.diagnostics))
	var bend: float = solver.diagnostics.bends_deg.rightHand
	assert(bend > 7.0 and bend < 140.0)
	var endpoint := rig.get_bone_global_pose(arm.end).origin
	var slip: float = largest_locked
	var printed_error: float = solver.diagnostics.arm_error_m
	var weight_before: float = solver.contacts.rightFoot.weight
	rig.reset_bone_poses()
	solver.solve(model, [], goal, 0.0, dt)
	assert(solver.contacts.rightFoot.releasing and solver.contacts.rightFoot.weight < weight_before)
	for i in fps / 2:
		rig.reset_bone_poses()
		solver.solve(model, [], goal, 0.0, dt)
	assert(solver.contacts.is_empty() and solver.diagnostics.arm_weight == 0.0)
	print("CONSTRAINT_METRICS ", fps, " FPS ankle_free_mm=", largest_unlocked*1000.0,
			" ankle_locked_mm=", slip*1000.0, " wrist_error_mm=", printed_error*1000.0)
	return endpoint

func _exercise_desktop() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	root.add_child(avatar)
	avatar.get_node("FrameRate").set_process(false)
	var local = avatar.local_pose
	local.reset_seed(314)
	var model = avatar.model
	var rig: Skeleton3D = model.skeleton
	var shoulder := rig.get_bone_global_pose(model.bones.rightUpperArm).origin
	local.set_reach_target(shoulder + Vector3(-0.20, 0.04, 0.19))
	avatar.preview_attention("target", Vector2.ZERO)
	for i in 36:
		await process_frame
	assert(avatar.preview_motion("point"))
	for i in 33:
		await process_frame
	var state: Dictionary = local.debug_state()
	assert(state.coordination.weight > 0.7 and state.coordination.turn_deg.length() > 1.0, str(state))
	assert(state.head_deg.length() > 0.9)
	if "rightHand" in local.constraints.chains:
		assert(state.ik.arm_weight > 0.7 and state.ik.arm_error_m < 0.10, str(state.ik))
		assert(state.contacts.has_all(["leftFoot", "rightFoot"]))
		assert(not local._finger_groups.is_empty() and local._springs)
		local.set_feature("secondary", false)
		assert(not local._springs.active)
	else:
		assert(state.contacts.is_empty() and state.ik.arm_weight == 0.0)
	local.set_feature("coordinator", false)
	local.set_feature("ik", false)
	local.set_feature("micro", false)
	await process_frame
	state = local.debug_state()
	assert(state.coordination.weight == 0.0 and state.contacts.is_empty() and state.ik.is_empty())
	local.set_feature("ik", true)
	avatar.set_action("walk")
	for i in 25:
		await process_frame
	assert(local.constraints.contacts.is_empty())
	avatar.free()

func _check_pointing_hand() -> void:
	# The actual index ray and distal landmarks include wrist FK, finger curl and IK.
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	root.add_child(avatar)
	avatar.get_node("FrameRate").set_process(false)
	avatar.motion.enable_transport()
	avatar.local_pose.reset_seed(7129)
	avatar.preview_attention("target", Vector2(0.68, -0.22))
	var m = avatar.model
	var rig: Skeleton3D = m.skeleton
	var observed := {"angle":180.0, "tip_lead":0.0}
	var sample := func():
		var dir: Vector3 = (avatar.local_pose.coordinator.target - rig.get_bone_global_pose(m.bones.rightUpperArm).origin).normalized()
		var index_prox := rig.get_bone_global_pose(m.finger_bones.rightIndexProximal).origin
		var index_tip := rig.get_bone_global_pose(m.finger_bones.rightIndexDistal).origin
		var middle_tip := rig.get_bone_global_pose(m.finger_bones.rightMiddleDistal).origin
		observed.angle = rad_to_deg((index_tip - index_prox).angle_to(dir))
		observed.tip_lead = dir.dot(index_tip - middle_tip)
	avatar.local_pose.modification_processed.connect(sample)
	for i in 50:
		await process_frame
	assert(avatar.motion.redirect_gesture("point"))
	for i in 48:
		await process_frame
	assert(observed.angle < 5.0 and observed.tip_lead > 0.022, str(observed))
	avatar.preview_attention("target", Vector2.ZERO)
	for i in 120:
		await process_frame
	assert(avatar.local_pose.dynamics.head_degrees.length() < 0.1)
	assert(avatar.local_pose.pointing_hand.weight < 0.001)
	avatar.free()

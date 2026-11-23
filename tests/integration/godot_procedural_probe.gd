extends SceneTree
## Deterministic clocks plus real AnimationPlayer/Skeleton3D/Blend Shape outputs.

const Dynamics = preload("res://scripts/ProceduralMotion.gd")
const LocalPose = preload("res://scripts/LocalPose.gd")
const Face = preload("res://scripts/ExpressionController.gd")
const Model = preload("res://scripts/AvatarModel.gd")


func _initialize() -> void:
	call_deferred("_exercise")


func _exercise() -> void:
	_check_gaze_and_balance()
	var stage := Node3D.new()
	root.add_child(stage)
	var model = Model.new()
	assert(model.load_file(OS.get_environment("ANGELA_PROBE_RIG")))
	stage.add_child(model.scene)
	_check_morphs(model)
	await _check_skeleton(stage, model)
	print("Procedural layers passed")
	quit()


func _check_gaze_and_balance() -> void:
	var motion = Dynamics.new()
	motion.rng.seed = 41
	motion.set_attention("target", Vector2(20, 0))
	motion.advance(1.0 / 60.0, Vector2.LEFT, "idle", 0)
	assert(motion.eye_degrees.x > motion.head_degrees.x * 2.0)
	for i in 60:
		motion.advance(1.0 / 60.0, Vector2.LEFT, "idle", 0)
	assert(motion.head_degrees.x > 12 and motion.head_degrees.x <= motion.HEAD_LIMIT.x)
	assert(motion.eye_degrees.abs().x <= motion.EYE_LIMIT.x)
	motion.advance(0.02, Vector2.ZERO, "idle", 1.0)
	assert(motion.head_degrees.x < 3)
	motion.set_attention("none")
	for i in 90:
		motion.advance(1.0 / 60.0, Vector2.RIGHT, "idle", 0)
	assert(motion.head_degrees.length() < 0.02 and motion.eye_degrees.length() < 0.02)
	# The direction is held during a fixation, then acquired smoothly.
	motion.set_attention("user")
	motion.advance(0.01, Vector2.LEFT, "idle", 0)
	var left_fix: float = motion.gaze.x
	motion.advance(0.01, Vector2.RIGHT, "idle", 0)
	assert(motion.gaze.x < left_fix)
	var changes := 0
	var last_at := -1000
	var last_pose: float = motion._balance_target
	var max_balance := 0.0
	var inhale := false
	var exhale := false
	for i in 3600:
		var before: float = motion.balance
		motion.advance(0.05, Vector2.ZERO, "idle", 0)
		max_balance = maxf(max_balance, absf(motion.balance))
		assert(absf(motion.balance - before) < 0.065)
		if not is_equal_approx(last_pose, motion._balance_target):
			assert(i - last_at >= 239)
			changes += 1
			last_at = i
			last_pose = motion._balance_target
		inhale = inhale or motion.breath > 0.7
		exhale = exhale or motion.breath < -0.7
	assert(changes >= 5 and changes <= 16 and max_balance > 0.1 and max_balance <= 1.0 and inhale and exhale)
	for i in 100:
		motion.advance(0.05, Vector2.ZERO, "walk", 0)
	assert(absf(motion.balance) < 0.001)


func _check_morphs(model) -> void:
	var face = Face.new()
	face.model = model
	face._rng.seed = 17
	face._next_blink = face._clock + 2.0
	face.set_context("thinking", "neutral", 0.0)
	var focused: float = face.debug_state().next_blink_s
	face.set_context("idle", "anxious", 1.0)
	assert(face.debug_state().next_blink_s < focused)
	face.set_context("idle", "neutral", 0.0)
	var gaps := []
	for i in 5:
		face._process(face.debug_state().next_blink_s + 0.001)
		gaps.append(face.debug_state().next_blink_s)
	assert(gaps.max() - gaps.min() > 0.5)
	face.speaking = true
	face.voice_mouth = 0.67
	face._process(0.060)
	var lid: Array = model.expressions.blink[0]
	var mouth: Array = model.expressions.aa[0]
	assert(lid[0].get_blend_shape_value(lid[1]) > 0.65 * lid[2])
	assert(is_equal_approx(mouth[0].get_blend_shape_value(mouth[1]), 0.67 * mouth[2]))
	# A model with no expression bindings still advances its independent blink clock.
	var bindings: Dictionary = model.expressions
	model.expressions = {}
	face._process(0.016)
	model.expressions = bindings
	face.free()


func _check_skeleton(stage: Node3D, model) -> void:
	var rig: Skeleton3D = model.skeleton
	var player := AnimationPlayer.new()
	stage.add_child(player)
	var clip := Animation.new()
	clip.length = 8.0
	var arm: int = model.bones.leftUpperArm
	var head: int = model.bones.head
	var arm_pose := rig.get_bone_rest(arm).basis.get_rotation_quaternion() * Quaternion(Vector3.RIGHT, 0.45)
	var head_pose := rig.get_bone_rest(head).basis.get_rotation_quaternion() * Quaternion(Vector3.BACK, 0.24)
	for entry in [[arm, arm_pose], [head, head_pose]]:
		var track := clip.add_track(Animation.TYPE_ROTATION_3D)
		clip.track_set_path(track, NodePath("%s:%s" % [stage.get_path_to(rig), rig.get_bone_name(entry[0])]))
		clip.rotation_track_insert_key(track, 0.0, entry[1])
	var library := AnimationLibrary.new()
	library.add_animation("held", clip)
	player.add_animation_library("", library)
	player.play("held")
	player.advance(0.0)
	var pose = LocalPose.new()
	pose.model = model
	pose.set_gaze_attention("target", Vector2.RIGHT)
	rig.add_child(pose)
	var measured := {"calls": 0, "max_arm_error": 0.0, "max_head_error": 0.0}
	pose.modification_processed.connect(func():
		var axes := rig.get_bone_global_rest(head).basis.get_rotation_quaternion()
		var angle: Vector2 = pose.dynamics.head_degrees * PI / 180.0
		var expected := head_pose * axes.inverse() * Quaternion.from_euler(Vector3(angle.y, angle.x, 0)) * axes
		measured.max_head_error = maxf(measured.max_head_error, expected.angle_to(rig.get_bone_pose_rotation(head)))
		measured.max_arm_error = maxf(measured.max_arm_error, arm_pose.angle_to(rig.get_bone_pose_rotation(arm)))
		measured.calls += 1)
	await create_timer(0.6).timeout
	assert(measured.calls > 2 and measured.max_head_error < 0.002 and measured.max_arm_error < 0.002, str(measured))
	assert(pose.gaze.x > 0.80)
	if OS.get_environment("ANGELA_PROBE_RIG").ends_with(".vrm"):
		assert(pose._springs and pose._springs.setting_count > 0)
		assert(pose._springs.get_index() > pose.get_index())
		assert(not pose._fallback_hair.any(func(index): return model.spring_bones.has(index)))
		var index: int = model.spring_chains[0][0].bone
		var spring_poses: Array[Quaternion] = []
		pose._springs.modification_processed.connect(func(): spring_poses.append(rig.get_bone_pose_rotation(index)))
		pose.set_gaze_attention("target", Vector2.LEFT)
		await create_timer(0.4).timeout
		assert(spring_poses.any(func(rotation): return spring_poses.front().angle_to(rotation) > 0.001))
		pose.set_motion_active(false)
		assert(not pose._springs.active)
		pose.set_motion_active(true)
	else:
		assert(not pose._springs and not pose._fallback_hair.is_empty())
	# Optional eyes and chest can be absent; the head still follows the target.
	for role in ["leftEye", "rightEye", "neck", "chest", "leftShoulder", "rightShoulder"]:
		model.bones.erase(role)
	await create_timer(0.05).timeout

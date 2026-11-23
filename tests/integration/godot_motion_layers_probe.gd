extends SceneTree
## Drive Godot's real AnimationTree in fixed steps and compare bones to an unlayered twin.

const Model = preload("res://scripts/AvatarModel.gd")
const Motion = preload("res://scripts/AnimationController.gd")
const STEP := 1.0 / 60.0
const PLACEHOLDER := "res://assets/characters/placeholder/observatory.glb"

func _initialize() -> void:
	call_deferred("_run")


func _rig(sparse := false) -> Dictionary:
	var model := Model.new()
	var path := OS.get_environment("ANGELA_AVATAR_PATH")
	assert(model.load_file(PLACEHOLDER if path.is_empty() else path))
	if sparse:
		for role in model.bones.keys():
			if role not in ["hips", "head"]:
				model.bones.erase(role)
	var stage := Node3D.new()
	root.add_child(stage)
	stage.add_child(model.scene)
	var motion := Motion.new()
	motion.name = "Motion"
	stage.add_child(motion)
	var tree := AnimationTree.new()
	stage.add_child(tree)
	tree.anim_player = "../Motion"
	tree.callback_mode_process = AnimationMixer.ANIMATION_CALLBACK_MODE_PROCESS_MANUAL
	motion.setup(model, tree)
	motion.set_process(false)
	tree.advance(0)
	return {"stage":stage, "model":model, "motion":motion, "tree":tree}


func _step(rig: Dictionary, count := 1) -> void:
	for _i in count:
		rig.tree.advance(STEP)
		rig.motion._process(STEP)


func _bone(rig: Dictionary, role: String) -> Quaternion:
	return rig.model.skeleton.get_bone_pose_rotation(rig.model.bones[role])


func _assert_base_transition(rig: Dictionary, reference: Dictionary) -> void:
	var skeleton: Skeleton3D = rig.model.skeleton
	var hips: int = rig.model.bones.hips
	_step(rig, 3)
	_step(reference, 3)
	var initial := skeleton.get_bone_pose_position(hips)
	var previous := initial
	var largest_step := 0.0
	rig.motion.set_action("seated")
	reference.motion.set_action("seated")
	for i in 40:
		_step(rig)
		_step(reference)
		var next := skeleton.get_bone_pose_position(hips)
		largest_step = maxf(largest_step, previous.distance_to(next))
		previous = next
		if i == 2:
			var blend: Dictionary = rig.motion.snapshot()
			assert(blend.base_from == "idle" and blend.weights.base > 0.0 and blend.weights.base < 1.0,
					"Idle and seated must crossfade")
	var travel := initial.distance_to(previous)
	assert(travel > 0.01 and largest_step < travel * 0.24, "Hip height must settle over several frames")
	rig.motion.set_action("idle")
	reference.motion.set_action("idle")
	_step(rig, 40)
	_step(reference, 40)


func _assert_layers(rig: Dictionary, reference: Dictionary) -> void:
	var motion = rig.motion
	assert(motion.has_base("idle") and motion.has_base("walk"))
	assert(motion.has_base("seated") and motion.has_base("formal_walk"))
	assert(motion.snapshot().available.upper.has("reach_forward"))
	assert(motion.snapshot().available.upper.has("fixture_hold"))
	assert(not motion.play_gesture("fixture_hold")) # Only valid while walking.
	motion.set_action("walk")
	reference.motion.set_action("walk")
	_step(rig, 24)
	_step(reference, 24)
	assert(motion.play_gesture("fixture_hold") and motion.play_gesture("nod"))
	assert(not motion.play_gesture("fixture_hold"))
	var arm := _bone(rig, "rightLowerArm")
	var largest_step := 0.0
	for i in 24:
		_step(rig)
		_step(reference)
		assert(_bone(rig, "leftUpperLeg").angle_to(_bone(reference, "leftUpperLeg")) < 0.002)
		assert(_bone(rig, "leftUpperArm").angle_to(_bone(reference, "leftUpperArm")) < 0.002)
		var next := _bone(rig, "rightLowerArm")
		largest_step = maxf(largest_step, arm.angle_to(next))
		arm = next
	assert(largest_step < deg_to_rad(15.0))
	assert(arm.angle_to(_bone(reference, "rightLowerArm")) > deg_to_rad(25))
	assert(_bone(rig, "head").angle_to(_bone(reference, "head")) > deg_to_rad(2))
	var snap: Dictionary = motion.snapshot()
	assert(snap.weights.upper > 0.9 and snap.weights.head > 0.9)
	assert(snap.gestures == {"upper":"fixture_hold", "head":"nod"})
	assert(snap.cooldowns.has("fixture_hold"))
	# Higher priority preempts at a fade boundary; lower priority cannot preempt.
	assert(motion.play_gesture("fixture_urgent"))
	assert(not motion.play_gesture("palm_up"))
	assert(motion.snapshot().suspended.upper == ["fixture_hold"])
	var position_before: float = rig.tree.get("parameters/upperClip/current_position")
	_step(rig, 10)
	assert(motion.snapshot().gestures.upper == "fixture_urgent")
	for i in 90:
		_step(rig)
		if motion.snapshot().gestures.upper == "fixture_hold":
			break
	assert(motion.snapshot().gestures.upper == "fixture_hold")
	_step(rig, 2)
	var resumed_at: float = rig.tree.get("parameters/upperClip/current_position")
	assert(resumed_at >= position_before - STEP and resumed_at < position_before + 0.12)
	motion.set_action("idle")
	_step(rig, 30)
	assert(motion.snapshot().gestures == {"upper":"", "head":""})
	assert(motion.playback.get_current_node() == &"idle")
	motion.set_action("walk")
	assert(not motion.play_gesture("fixture_hold")) # Cooldown survives cancellation.
	assert(motion.play_gesture("point"))
	assert(motion.play_gesture("tilt"))
	_step(rig, 4)
	motion.cancel_gesture("point")
	_step(rig, 25)
	assert(motion.snapshot().gestures == {"upper":"", "head":"tilt"})
	motion.cancel_gestures()
	_step(rig, 25)
	assert(not motion.has_gesture())


func _run() -> void:
	var rig := _rig()
	var first_arm := _bone(rig, "leftUpperArm")
	var arm_rest: Quaternion = rig.model.skeleton.get_bone_rest(rig.model.bones.leftUpperArm).basis.get_rotation_quaternion()
	assert(first_arm.angle_to(arm_rest) > deg_to_rad(20), "First visible pose must already lower the arms")
	var reference := _rig()
	await process_frame
	_assert_base_transition(rig, reference)
	_assert_layers(rig, reference)
	var sparse := _rig(true)
	await process_frame
	assert(sparse.motion.has_base("walk") and not sparse.motion.play_gesture("palm_up"))
	assert(sparse.motion.play_gesture("nod"))
	_step(sparse, 15)
	assert(sparse.motion.layer_weight("head") > 0.9)
	print("Native motion layers passed")
	quit()

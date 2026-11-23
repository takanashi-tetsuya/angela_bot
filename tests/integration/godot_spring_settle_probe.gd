extends SceneTree
## Compare the eight authored pigtail tips with the composed pose before native physics.

var elapsed := 0.0
var pre_spring := {}
var peak_during_sit := 0.0
var peak_after_settling := 0.0
var samples := 0

func _initialize() -> void:
	call_deferred("_exercise")


func _exercise() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	avatar.size = Vector2(350, 360)
	root.add_child(avatar)
	await process_frame
	var model = avatar.model
	var rig: Skeleton3D = model.skeleton
	assert(avatar.model_path == OS.get_environment("ANGELA_AVATAR_PATH"))
	assert(avatar.local_pose._springs and not model.spring_chains.is_empty())
	var tips: Array[int] = []
	for chain in model.spring_chains:
		tips.append(chain.back().bone)
	var torso := rig.get_bone_global_rest(model.bones.head).origin.distance_to(
			rig.get_bone_global_rest(model.bones.hips).origin)
	assert(torso > 0.0)
	avatar.local_pose.modification_processed.connect(func():
		for tip in tips:
			pre_spring[tip] = rig.get_bone_global_pose(tip).origin)
	rig.skeleton_updated.connect(func():
		if elapsed < 112.0 / 24.0 or pre_spring.is_empty():
			return
		for tip in tips:
			var displacement: float = rig.get_bone_global_pose(tip).origin.distance_to(pre_spring[tip]) / torso
			if elapsed < 160.0 / 24.0:
				peak_during_sit = maxf(peak_during_sit, displacement)
			else:
				peak_after_settling = maxf(peak_after_settling, displacement)
		samples += 1)
	avatar.preview_attention("target", Vector2.ZERO)
	var argument := OS.get_environment("ANGELA_PROBE_FPS")
	var fps := 24 if argument.is_empty() else argument.to_int()
	assert(fps in [24, 30, 60, 144])
	var walk := fps
	var idle := roundi(60.0 * fps / 24.0)
	var sit := roundi(112.0 * fps / 24.0)
	for i in ceili(400.0 * fps / 24.0):
		elapsed = float(i) / fps
		match i:
			walk: assert(avatar.preview_motion("walk"))
			idle:
				assert(avatar.preview_motion("idle"))
				assert(avatar.preview_motion("explain"))
				assert(avatar.preview_motion("tilt"))
				avatar.preview_attention("target", Vector2(-0.6, -0.1))
			sit:
				assert(avatar.preview_motion("seated"))
				assert(avatar.preview_motion("nod"))
				avatar.preview_attention("target", Vector2(0.6, 0.0))
		await process_frame
	# Observe the same ten-second interval beginning two seconds after entry at every step size.
	assert(samples >= floori(280.0 * fps / 24.0) and peak_during_sit > 0.001)
	assert(peak_during_sit < 0.65, "tip displacement during transition / torso length: %f" % peak_during_sit)
	assert(peak_after_settling < 0.16, "settled tip displacement / torso length: %f" % peak_after_settling)
	print("Hair settled: ", peak_during_sit, " -> ", peak_after_settling)
	quit()

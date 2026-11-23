extends SceneTree
## Compare the eight authored pigtail tips with the composed pose before native physics.

var frame := 0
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
		if frame < 112 or pre_spring.is_empty():
			return
		for tip in tips:
			var displacement: float = rig.get_bone_global_pose(tip).origin.distance_to(pre_spring[tip]) / torso
			if frame < 160:
				peak_during_sit = maxf(peak_during_sit, displacement)
			else:
				peak_after_settling = maxf(peak_after_settling, displacement)
		samples += 1)
	avatar.preview_attention("target", Vector2.ZERO)
	for i in 400:
		frame = i
		match i:
			24: assert(avatar.preview_motion("walk"))
			60:
				assert(avatar.preview_motion("idle"))
				assert(avatar.preview_motion("explain"))
				assert(avatar.preview_motion("tilt"))
				avatar.preview_attention("target", Vector2(-0.6, -0.1))
			112:
				assert(avatar.preview_motion("seated"))
				assert(avatar.preview_motion("nod"))
				avatar.preview_attention("target", Vector2(0.6, 0.0))
		await process_frame
	# At fixed 24 FPS, sample ten seconds of held sitting starting two seconds after entry.
	assert(samples >= 280 and peak_during_sit > 0.001)
	assert(peak_during_sit < 0.65, "tip displacement during transition / torso length: %f" % peak_during_sit)
	assert(peak_after_settling < 0.16, "settled tip displacement / torso length: %f" % peak_after_settling)
	print("Hair settled: ", peak_during_sit, " -> ", peak_after_settling)
	quit()

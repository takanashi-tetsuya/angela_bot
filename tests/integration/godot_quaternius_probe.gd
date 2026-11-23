extends SceneTree
## Check the remapped limb directions and the in-place root of the real catalog clips.


func _initialize() -> void:
	call_deferred("_run")


func _run() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	avatar.size = Vector2(350, 288)
	root.add_child(avatar)
	var rig: Skeleton3D = avatar.model.skeleton
	var ids: Dictionary = avatar.model.bones
	var motion = avatar.motion
	var spec = motion.catalog.entries["idle"]
	assert(spec.quaternion_keys and is_equal_approx(spec.duration, 2.5))
	for clip in ["idle", "walk", "seated", "formal_walk", "explain", "reach_forward"]:
		assert(motion.has_animation(clip) and motion.catalog.entries[clip].quaternion_keys)
	# Leave the tree on its normal clock. Changing its callback mode resets playback.
	avatar.local_pose.set_motion_active(false)
	await create_timer(0.45).timeout
	var hip := rig.get_bone_global_pose(ids.hips).origin
	var scale_y := rig.get_bone_global_rest(ids.head).origin.distance_to(rig.get_bone_global_rest(ids.hips).origin)
	var upper := rig.get_bone_global_pose(ids.leftUpperArm).origin
	var elbow := rig.get_bone_global_pose(ids.leftLowerArm).origin
	assert(elbow.y < upper.y - 0.12 * scale_y, "Rest arms did not lower from the source T-pose")
	avatar.set_action("seated")
	await create_timer(0.78).timeout
	var seated := rig.get_bone_global_pose(ids.hips).origin
	assert(hip.y - seated.y > 0.35 * scale_y, "Source seated height did not retarget")
	assert(Vector2(hip.x, hip.z).distance_to(Vector2(seated.x, seated.z)) < 0.0001)
	var thigh := rig.get_bone_global_pose(ids.leftUpperLeg).origin
	var knee := rig.get_bone_global_pose(ids.leftLowerLeg).origin
	assert(absf(thigh.z - knee.z) > 0.5 * thigh.distance_to(knee), "Seated thighs should approach horizontal")
	avatar.set_action("walk")
	await create_timer(0.80).timeout
	var a := rig.get_bone_pose_rotation(ids.leftUpperLeg)
	await create_timer(0.40).timeout
	assert(a.angle_to(rig.get_bone_pose_rotation(ids.leftUpperLeg)) > deg_to_rad(8.0))
	print("Reference motions passed")
	quit()

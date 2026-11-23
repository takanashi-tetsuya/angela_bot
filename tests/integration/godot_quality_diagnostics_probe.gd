extends SceneTree
const Diagnostics = preload("res://playground/quality/PoseDiagnostics.gd")

func _initialize() -> void:
	call_deferred("_run")


func _run() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	root.add_child(avatar)
	await process_frame
	var diagnostics := Diagnostics.new()
	diagnostics.bind(avatar)
	var rig: Skeleton3D = avatar.model.skeleton
	var head: int = avatar.model.bones.head
	diagnostics.capture()
	diagnostics.sample(1.0/60.0)
	diagnostics.capture()
	diagnostics.sample(1.0/60.0)
	var original := rig.get_bone_pose_rotation(head)
	rig.set_bone_pose_rotation(head,original*Quaternion(Vector3.RIGHT,deg_to_rad(110)))
	diagnostics.capture()
	diagnostics.sample(1.0/60.0)
	assert(diagnostics.peak.step_deg > 100 and diagnostics.peak.speed_deg_s > 6000)
	assert(diagnostics.peak.accel_deg_s2 > 100000 and diagnostics.peak.rom_excess_deg > 20)
	assert(Diagnostics.rotation_vector(original,-original).is_zero_approx())
	var arm: int = avatar.model.bones.leftLowerArm
	var chest: Vector3 = rig.get_bone_global_pose(avatar.model.bones.chest).origin
	var parent_pose := rig.get_bone_global_pose(rig.get_bone_parent(arm))
	rig.set_bone_pose_position(arm,parent_pose.affine_inverse() * chest)
	diagnostics.capture()
	diagnostics.sample(1.0/60.0)
	assert(diagnostics.peak.torso_overlap_cm > 0.6)
	avatar.motion.enable_transport()
	assert(avatar.motion.redirect_gesture("wave"))
	assert(avatar.motion.redirect_gesture("nod"))
	for i in 10:
		avatar.motion._process(1.0/60.0)
	var path: NodePath = avatar.motion.catalog.tracks_by_role.head
	var clip: Animation = avatar.motion.get_animation("wave")
	var track := clip.add_track(Animation.TYPE_ROTATION_3D)
	clip.track_set_path(track,path)
	clip.rotation_track_insert_key(track,0,Quaternion.IDENTITY)
	var graph: AnimationNodeBlendTree = avatar.get_node("World/Stage/Tree").tree_root
	var shot: AnimationNodeOneShot = graph.get_node("upperShot")
	shot.set_filter_path(path,true)
	diagnostics.capture()
	diagnostics.sample(1.0/60.0)
	assert(diagnostics.peak.writer_conflicts >= 1)
	print("Injected quality faults detected")
	quit()

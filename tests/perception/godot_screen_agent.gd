extends SceneTree

const DesktopMotion := preload("res://scripts/DesktopMotion.gd")

func _initialize() -> void:
	call_deferred("_run")

func _run() -> void:
	var studio = load("res://playground/AnimationPlayground.tscn").instantiate()
	root.add_child(studio)
	await process_frame
	var inspector = studio.get_node("%Inspector")
	var panel = inspector.get_node("ScreenAgent")
	var requested_model := OS.get_environment("ANGELA_AVATAR_PATH")
	assert(requested_model.is_empty() or panel._avatar.model_path == requested_model)
	inspector.current_tab = panel.get_index()
	await process_frame
	assert(studio.find_child("EventClient",true,false) == null)
	var paths := OS.get_cmdline_user_args()
	assert(panel.load_replay(paths[0]))
	var count: int = panel._frames.size()
	assert(not panel.load_replay(paths[1]) and panel._frames.size() == count)
	panel.rewind()
	var objects := false
	var performed := false
	var target := false
	var crouched := false
	var reacted := false
	for index in count:
		panel.step()
		objects = objects or not panel._canvas.objects.is_empty()
		performed = performed or (not panel._active_id.is_empty() and panel._active_id != "touch")
		target = target or panel._canvas.target.x >= 0
		crouched = crouched or (panel._avatar._autonomous_base == "examine_crouch" and absf(panel._avatar.skill_yaw) > 90)
		reacted = reacted or (panel._skills._reacting and panel._avatar.face.emotion == "surprised")
	assert(objects and performed and target and crouched and reacted)
	panel.rewind()
	assert(panel._at == 0 and panel._active_id.is_empty() and panel._canvas.objects.is_empty())
	panel.play()
	assert(panel.is_processing())
	inspector.current_tab = 0
	assert(not panel.is_processing() and not panel._canvas.visible)
	await _check_inspection(panel._skills, panel._avatar)
	print("Production screen planner replay and Godot embodied skill passed")
	quit()


func _check_inspection(skills, avatar) -> void:
	var surface := Rect2(.20,.30,.40,.40)
	var wide := {"x":.53, "y":.47, "box":[.23,.40,.83,.54]}
	var points := DesktopMotion.project_fixations(wide, surface)
	assert(points.size() == 3 and points[1].x < points[0].x and points[2].x > points[0].x)
	var tall := DesktopMotion.project_fixations({"x":.4,"y":.5,"box":[.38,.24,.42,.76]}, surface)
	assert(tall.size() == 3 and absf(tall[2].y - tall[1].y) > .2)
	assert(DesktopMotion.project_fixations({"x":.4,"y":.5,"box":[.399,.499,.401,.501]}, surface).size() == 1)
	assert(DesktopMotion.project_fixations({"x":.4,"y":.5}, surface).size() == 1)
	assert(DesktopMotion.project_fixations({"x":.4,"y":.5,"box":[.8,.4,.9,.6]}, surface).is_empty())
	avatar.preview_reset()
	assert(skills.begin("observe", points))
	var rig: Skeleton3D = avatar.model.skeleton
	var samples: Array[Quaternion] = []
	var sample_head := func(): samples.append(rig.get_bone_pose_rotation(avatar.model.bones.head))
	avatar.local_pose.modification_processed.connect(sample_head)
	await create_timer(.45).timeout
	assert(samples.size() >= 2)
	var initial: Quaternion = samples[-1]
	skills.update_target(.80)
	assert(avatar.local_pose.dynamics.target.is_equal_approx(points[0]))
	skills.update_target(.10)
	assert(avatar.local_pose.dynamics.target.is_equal_approx(points[1]))
	await create_timer(.45).timeout
	var excursion := rad_to_deg(initial.angle_to(samples[-1]))
	assert(excursion > 1.0 and excursion < 20.0, str(excursion))
	avatar.local_pose.modification_processed.disconnect(sample_head)
	skills.update_target(30.0)
	assert(avatar.local_pose.dynamics.target.is_equal_approx(points[2]))
	skills.end()

	# A completed turn and its following lean use the same body-local bearing.
	assert(skills.begin("turn_toward", points))
	avatar.motion.desktop_gait.yaw = avatar.skill_yaw
	skills.update_target(0.0)
	var turned: Vector2 = avatar.local_pose.dynamics.target
	skills.end(false)
	assert(skills.begin("lean_forward", points))
	assert(avatar.local_pose.dynamics.target.is_equal_approx(turned))
	assert(skills.react("startled","tap") and avatar.face.emotion == "surprised")
	assert(avatar.skill_yaw == 0.0 and avatar._autonomous_base.is_empty())
	skills.update_target(3.0)
	assert(avatar.local_pose.dynamics.attention == "user")
	skills.end()
	assert(avatar.face.emotion != "surprised")
	print("Target-specific gaze moved final head pose ", excursion, " degrees")

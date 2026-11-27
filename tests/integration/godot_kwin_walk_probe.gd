extends SceneTree
## Observe the real avatar while the private server drives the production walk protocol.

var main
var walk_began := 0
var first_frame := 0
var peak_yaw := 0.0
var approach_samples := PackedVector2Array()


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_listen")


func _listen() -> void:
	var avatar = main.get_node("Avatar")
	var motion = main.get_node("DesktopMotion")
	motion.walk_progress.connect(func(_displacement, _seconds):
		if main._performance.active_action == "approach" and avatar.local_pose.dynamics.attention == "target":
			approach_samples.append(avatar.local_pose.dynamics.head_degrees))
	process_frame.connect(func():
		if motion.is_walking():
			var yaw := rad_to_deg(atan2(avatar.get_node("World/Stage").basis.z.x, avatar.get_node("World/Stage").basis.z.z))
			if absf(yaw) > absf(peak_yaw):
				peak_yaw = yaw)
	main.get_node("EventClient").received.connect(func(kind, data):
		if kind == "autonomy.skill" and data.skill == "crouch_and_examine":
			create_timer(1.8).timeout.connect(_tap_crouching_pet))
	motion.walking_changed.connect(func(moving):
		print("MOTION_ANIMATION ", moving, " ", avatar.motion.action)
		if moving:
			peak_yaw = 0.0
			walk_began = Time.get_ticks_usec()
			first_frame = Engine.get_process_frames()
		else:
			var seconds := (Time.get_ticks_usec() - walk_began) / 1000000.0
			print("WALK_TIMING seconds=", seconds, " mean_fps=", (Engine.get_process_frames() - first_frame) / seconds))
	motion.walk_finished.connect(func(_status, _detail):
		if not approach_samples.is_empty():
			var first := approach_samples[0]
			var excursion := 0.0
			for angles in approach_samples:
				excursion = maxf(excursion, angles.distance_to(first))
			print("APPROACH_GAZE ", JSON.stringify({"samples":approach_samples.size(), "excursion_deg":excursion}))
			approach_samples.clear()
		var gait = avatar.motion.desktop_gait
		print("GAIT ", JSON.stringify({"yaw": peak_yaw, "rate": gait.speed, "phase": gait.phase,
			"target": gait.target_phase, "stride_world": avatar._stride_world})))


func _tap_crouching_pet() -> void:
	var avatar = main.get_node("Avatar")
	var handle = main.get_node("DragHandle")
	var rig: Skeleton3D = avatar.model.skeleton
	var hips: int = avatar.model.bones.hips
	var before := {"base": avatar.motion.action, "yaw": avatar.motion.desktop_gait.yaw,
		"hip_drop": rig.get_bone_rest(hips).origin.y - rig.get_bone_pose_position(hips).y}
	var open: bool = main.get_node("ChatBubble").visible
	var event := InputEventMouseButton.new()
	event.button_index = MOUSE_BUTTON_LEFT
	event.position = handle.size * 0.5
	for pressed in [true, false]:
		event.pressed = pressed
		handle._gui_input(event)
	print("TOUCH ", JSON.stringify({"before": before, "emotion": avatar.face.emotion,
		"chat_toggled": open != main.get_node("ChatBubble").visible}))

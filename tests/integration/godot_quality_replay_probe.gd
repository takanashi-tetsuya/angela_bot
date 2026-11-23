extends SceneTree

func _initialize() -> void:
	call_deferred("_run")


func _run() -> void:
	change_scene_to_file("res://playground/AnimationPlayground.tscn")
	await scene_changed
	var first_id := current_scene.get_instance_id()
	var tabs: TabContainer = current_scene.get_node("%Inspector")
	tabs.current_tab = 2
	var quality = tabs.get_tab_control(2)
	quality._when.value = 0.31
	quality._cap.select(0)
	quality._inertial.button_pressed = false
	quality._features.secondary.button_pressed = false
	quality._show_bones.button_pressed = true
	quality._request("C")
	await scene_changed
	await process_frame
	await process_frame
	assert(current_scene.get_instance_id() != first_id)
	tabs = current_scene.get_node("%Inspector")
	quality = tabs.get_tab_control(2)
	assert(tabs.current_tab == 2 and quality._running and quality.sequence.id == "C")
	assert(quality._when.value == 0.31 and Engine.max_fps == 30 and quality.overlay.visible)
	assert(not quality.avatar.motion.snapshot().transition.enabled)
	assert(not quality.avatar.local_pose.debug_state().features.secondary)
	print("Quality sequence recreated production avatar")
	quit()

extends SceneTree
## Exercise the assembled offline scene through its controls, then inspect the live rig.

func _initialize() -> void:
	call_deferred("_run")


func _select(control: OptionButton, id: String) -> void:
	for i in control.item_count:
		if control.get_item_metadata(i) == id:
			assert(not control.is_item_disabled(i))
			control.select(i)
			control.item_selected.emit(i)
			return
	assert(false, "Choice not offered: " + id)


func _run() -> void:
	var studio = load("res://playground/AnimationPlayground.tscn").instantiate()
	root.add_child(studio)
	await process_frame
	await process_frame
	var avatar = studio.get_node("%Avatar")
	assert(avatar.scene_file_path == "res://scenes/Avatar.tscn")
	assert(avatar.model.skeleton.get_bone_count() > 0)
	assert(studio.find_child("EventClient", true, false) == null)
	assert(studio.find_child("DesktopMotion", true, false) == null)
	var tabs: TabContainer = studio.get_node("%Inspector")
	assert(tabs.get_tab_count() == 3 and root.size.x >= 760 and not root.borderless)
	assert(studio.get_node("%Rig").size.x > 120)
	var controls = tabs.find_child("MotionPanel", true, false)
	var base: OptionButton = controls.find_child("BaseMotion", true, false)
	var missing_entry := false
	for i in base.item_count:
		if "轉身" in base.get_item_text(i):
			missing_entry = base.is_item_disabled(i)
	assert(missing_entry)
	_select(base, "fixture_stance")
	assert(avatar.motion.action == "fixture_stance")
	_select(base, "walk")
	assert(avatar.motion.action == "walk" and avatar.local_pose.action == "walk")
	_select(controls.find_child("UpperMotion", true, false), "wave")
	controls.find_child("UpperStrength", true, false).value = 0.45
	controls.find_child("PlayUpper", true, false).pressed.emit()
	var face = tabs.get_tab_control(1)
	tabs.current_tab = 1
	_select(face.get_node("%Mood"), "happy")
	face.get_node("%Intensity").value = 0.6
	for i in 12:
		avatar.motion._process(1.0 / 60.0)
	avatar.face._process(1.0)
	var snap: Dictionary = avatar.motion_snapshot()
	assert(snap.action == "walk" and snap.gestures.upper == "wave")
	assert(snap.weights.upper > 0.1 and snap.weights.upper <= 0.46)
	var happy: Array = avatar.model.expressions.happy[0]
	assert(happy[0].get_blend_shape_value(happy[1]) > 0.1)
	assert(is_equal_approx(avatar.face.intensity, 0.6))

	tabs.current_tab = 0
	controls.find_child("Pause", true, false).pressed.emit()
	controls.find_child("Timeline", true, false).value = 0.24
	assert(absf(avatar.motion.transport_state().position - 0.24) < 0.02)
	controls.find_child("Stop", true, false).pressed.emit()
	assert(is_zero_approx(avatar.motion.transport_state().position))
	var view = studio.get_node("%StageView")
	var picker: OptionButton = studio.get_node("%Views")
	_select(picker, "side")
	assert(view.camera.basis.z.x > 0.9)
	_select(picker, "desktop")
	assert(is_equal_approx(avatar.size.aspect(), 350.0 / 288.0))
	assert(view.camera.basis.is_equal_approx(Basis.IDENTITY))
	var wheel := InputEventMouseButton.new()
	wheel.button_index = MOUSE_BUTTON_WHEEL_UP
	wheel.pressed = true
	var original: float = view.camera.size
	view._gui_input(wheel)
	assert(view.camera.size < original and not studio.get_node("%Grid").disabled)
	tabs.current_tab = 2
	var quality = tabs.get_tab_control(2)
	quality._features.ik.button_pressed = false
	assert(not avatar.local_pose.debug_state().features.ik)
	quality._inertial.button_pressed = false
	assert(not avatar.motion.snapshot().transition.enabled)
	quality._inertial.button_pressed = true
	quality._record.button_pressed = true
	quality._show_bones.button_pressed = true
	quality._request("C")
	for i in 50:
		await process_frame
	quality.interrupt_now()
	assert(avatar.motion.snapshot().gestures.upper == "fold_arms")
	assert(quality.observer.samples > 0 and not quality._frames.is_empty())
	assert(quality.overlay.visible and not quality.observer.positions.is_empty())
	assert(quality.save_report("user://quality-test.json"))
	var exported: Dictionary = JSON.parse_string(FileAccess.get_file_as_string("user://quality-test.json"))
	assert(exported.sequence == "C" and exported.features.ik == false)
	assert(exported.samples_t_deg_deg_per_s.size() > 0)
	quality.stop()
	tabs.current_tab = 0
	assert(not quality.overlay.visible)
	print("Offline Playground controls passed")
	quit()

extends SceneTree
## Drive local state and real skeleton/morph output without a core or a compositor.

func _initialize() -> void:
	call_deferred("_exercise")


func _exercise() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	avatar.size = Vector2(350, 288)
	root.add_child(avatar)
	var model = avatar.model
	var expected := OS.get_environment("ANGELA_AVATAR_PATH")
	assert(avatar.model_path == (expected if not expected.is_empty() else avatar.PLACEHOLDER))
	assert(model.skeleton is Skeleton3D and model.bones.has("head") and not model.hair.is_empty())
	var head_rotations: Array[Quaternion] = []
	avatar.local_pose.modification_processed.connect(func():
		head_rotations.append(model.skeleton.get_bone_pose_rotation(model.bones.head)))
	await create_timer(0.4).timeout
	assert(head_rotations.size() > 1 and head_rotations.front().angle_to(head_rotations.back()) > 0.01)
	assert(avatar.motion.playback.get_current_node() == &"walk")
	assert(avatar.face.emotion == "happy")
	var binding: Array = model.expressions.happy[0]
	assert(binding[0].get_blend_shape_value(binding[1]) > 0.1)
	var leg: int = model.bones.leftUpperLeg
	var first: Quaternion = model.skeleton.get_bone_pose_rotation(leg)
	await create_timer(0.2).timeout
	assert(first.angle_to(model.skeleton.get_bone_pose_rotation(leg)) > 0.02)
	avatar.face._next_blink = avatar.face._clock + 0.02
	avatar.face.set_emotion("neutral")
	await create_timer(0.08).timeout
	binding = model.expressions.blink[0]
	assert(binding[0].get_blend_shape_value(binding[1]) > 0.15)
	for mode in ["think", "work", "remind", "confused", "speak", "idle"]:
		avatar.set_action(mode)
		await create_timer(0.23).timeout
		assert(String(avatar.motion.playback.get_current_node()) == mode)
		assert(avatar.face.speaking == (mode == "speak"))
	await _exercise_equipment(avatar)
	await _exercise_frame_rate_and_voice(avatar)
	assert(not model.Manifest._embedded_data_only({"buffers": [{"uri": "../outside.bin"}]}))
	assert(not model.Manifest._embedded_data_only({"nodes": [{"extensions": {"UnknownExtension": {}}}]}))
	assert(model.Manifest._embedded_data_only({"images": [{"uri":"data:image/png;base64,AAAA"}]}))
	print("Avatar probe passed")
	quit()


func _exercise_equipment(avatar) -> void:
	assert(not avatar.model.garment_bones.is_empty())
	assert(not avatar.local_pose.suit_lights.lights.is_empty())
	var cloth := []
	var hinge := []
	var lamp_levels := []
	var rig: Skeleton3D = avatar.model.skeleton
	var has_hinge: bool = not avatar.model.equipment_hinges.is_empty()
	assert(has_hinge or avatar.model_path != avatar.PLACEHOLDER)
	var sample := func():
		cloth.append(rig.get_bone_pose_rotation(avatar.model.garment_bones[0]))
		lamp_levels.append(avatar.local_pose.suit_lights._last_level)
		if has_hinge:
			hinge.append(rig.get_bone_pose_rotation(avatar.model.equipment_hinges[0]))
	avatar.local_pose.modification_processed.connect(sample)
	avatar.set_action("idle")
	await create_timer(0.2).timeout
	avatar.set_action("walk")
	await create_timer(0.8).timeout
	avatar.set_action("work")
	await create_timer(0.8).timeout
	assert(cloth.any(func(rotation): return cloth.front().angle_to(rotation) > 0.025))
	if has_hinge:
		assert(hinge.front().angle_to(hinge.back()) > 0.15)
	assert(lamp_levels.max() > 0.1)
	avatar.local_pose.modification_processed.disconnect(sample)


func _exercise_frame_rate_and_voice(avatar) -> void:
	var budget = avatar.get_node("FrameRate")
	avatar.set_action("think")
	await process_frame
	await process_frame
	assert(Engine.max_fps == budget.THINK_FPS)
	avatar.set_action("idle")
	avatar.set_voice_pending()
	await process_frame
	await process_frame
	assert(Engine.max_fps == budget.IDLE_FPS and not avatar.face.speaking)
	avatar.set_voice_mouth(0.72)
	await create_timer(0.2).timeout
	assert(Engine.max_fps == budget.INTERACTION_FPS and avatar.motion.action == "speak")
	var binding: Array = avatar.model.expressions.aa[0]
	assert(is_equal_approx(binding[0].get_blend_shape_value(binding[1]), 0.72 * binding[2]))
	avatar.set_voice_mouth(0.0)
	await process_frame
	await process_frame
	assert(is_zero_approx(binding[0].get_blend_shape_value(binding[1])))
	avatar.clear_voice_mouth()
	assert(not avatar.face.speaking)
	avatar.set_action("work")
	avatar.hide()
	await create_timer(0.2).timeout
	assert(Engine.max_fps == budget.HIDDEN_FPS and not avatar.local_pose.active)
	assert(avatar.get_node("World").render_target_update_mode == SubViewport.UPDATE_DISABLED)
	avatar.show()
	await create_timer(0.3).timeout
	assert(avatar.local_pose.active and avatar.motion.playback.get_current_node() == &"work")

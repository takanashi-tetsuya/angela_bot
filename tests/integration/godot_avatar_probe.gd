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
	assert(not model.Manifest._embedded_data_only({"buffers": [{"uri": "../outside.bin"}]}))
	assert(not model.Manifest._embedded_data_only({"nodes": [{"extensions": {"UnknownExtension": {}}}]}))
	assert(model.Manifest._embedded_data_only({"images": [{"uri":"data:image/png;base64,AAAA"}]}))
	print("Avatar probe passed")
	quit()

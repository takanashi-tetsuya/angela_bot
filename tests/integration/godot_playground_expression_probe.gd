extends SceneTree

func _initialize() -> void:
	call_deferred("_run")


func _pick(control: OptionButton, index: int) -> void:
	assert(index >= 0 and not control.is_item_disabled(index))
	control.select(index)
	control.item_selected.emit(index)


func _mood_index(control: OptionButton, feeling: String) -> int:
	for i in control.item_count:
		if control.get_item_metadata(i) == feeling:
			return i
	return -1


func _run() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	avatar.size = Vector2(350, 420)
	root.add_child(avatar)
	var expected := OS.get_environment("ANGELA_AVATAR_PATH")
	assert(avatar.model_path == (avatar.PLACEHOLDER if expected.is_empty() else expected))
	var panel = load("res://playground/panels/ExpressionPanel.tscn").instantiate()
	root.add_child(panel)
	panel.bind(avatar)
	var face = avatar.face
	var model = avatar.model
	var mood: OptionButton = panel.get_node("%Mood")
	var shape: OptionButton = panel.get_node("%Shape")
	var strength: HSlider = panel.get_node("%Intensity")
	var raw: HSlider = panel.get_node("%RawWeight")
	var lock: CheckBox = panel.get_node("%Override")
	var total := 0
	for mesh in model.meshes:
		total += mesh.get_blend_shape_count()
	assert(shape.item_count == total and total > 0)
	assert(not mood.is_item_disabled(_mood_index(mood, "neutral")))
	assert(panel.get_node("%Materials").visible == (model.pmx_materials != null))
	if expected.get_extension() == "pmx":
		assert(face.expression_binding("curious") == "curious")
		assert(total == 41 and model.finger_bones.size() == 30 and model.spring_chains.size() == 8)
		assert(model.skeleton.get_bone_count() == 235)
		for key in ["blink", "aa", "ih", "ou", "ee", "oh"]:
			assert(model.expressions[key][0][1] >= 0)
		_check_materials(panel, model.pmx_materials)
	else:
		assert(face.expression_binding("curious") == "surprised")
		assert("借用" in mood.get_item_text(_mood_index(mood, "curious")))
	if expected.is_empty():
		assert(face.expression_binding("confused") == "confused")
		assert(mood.is_item_disabled(_mood_index(mood, "relaxed")))
	_pick(mood, _mood_index(mood, "happy"))
	strength.value = 0.6
	assert(avatar.behavior.emotion == "happy" and is_equal_approx(face.intensity, 0.6))
	var happy: Array = model.expressions.happy[0]
	var angry: Array = model.expressions.angry[0]
	var mouth: Array = model.expressions.aa[0]
	face._process(1.0)
	assert(is_equal_approx(happy[0].get_blend_shape_value(happy[1]), 0.6 * 0.88 * happy[2]))

	# The inspector samples a live viseme until the user takes control.
	avatar.set_voice_mouth(0.7)
	face._process(0.1)
	var picker_id := -1
	var target_label: String = mouth[0].mesh.get_blend_shape_name(mouth[1])
	for i in shape.item_count:
		if shape.get_item_tooltip(i) == "%s / %s" % [mouth[0].name, target_label]:
			picker_id = i
			break
	_pick(shape, picker_id)
	assert(not raw.editable and absf(raw.value - 0.7 * mouth[2]) < 0.01)
	lock.button_pressed = true
	raw.value = 0.33
	face._process(0.1)
	assert(raw.editable and is_equal_approx(mouth[0].get_blend_shape_value(mouth[1]), 0.33))

	# Unrelated channels compose. Mutually exclusive authored moods resolve to the latest.
	assert(face.set_shape_override(happy[0], happy[1], 0.65))
	assert(face.override_count() == 2)
	assert(face.set_shape_override(angry[0], angry[1], 0.42))
	assert(face.override_count() == 2 and face.shape_override(happy[0], happy[1]) < 0)
	face._process(0.1)
	assert(is_zero_approx(happy[0].get_blend_shape_value(happy[1])))
	assert(is_equal_approx(angry[0].get_blend_shape_value(angry[1]), 0.42))
	assert(is_equal_approx(mouth[0].get_blend_shape_value(mouth[1]), 0.33))
	raw.value = 0.0
	face._process(0.05)
	assert(is_zero_approx(mouth[0].get_blend_shape_value(mouth[1])))
	panel.get_node("%Clear").pressed.emit()
	face._process(1.0)
	assert(face.override_count() == 0 and not raw.editable and not lock.button_pressed)
	assert(is_equal_approx(mouth[0].get_blend_shape_value(mouth[1]), 0.7 * mouth[2]))
	assert(is_equal_approx(happy[0].get_blend_shape_value(happy[1]), 0.6 * 0.88 * happy[2]))
	assert(not face.set_shape_override(mouth[0], -1, 0.3))
	assert(not face.set_shape_override(mouth[0], mouth[1], NAN))

	# Untagged raw targets must regain the original mesh value after override release.
	var authored: Dictionary = model.expressions
	model.expressions = {"happy": []}
	mouth[0].set_blend_shape_value(mouth[1], 0.19)
	face.set_shape_override(mouth[0], mouth[1], 0.83)
	face._process(0.01)
	face.clear_shape_override(mouth[0], mouth[1])
	face.set_shape_override(mouth[0], mouth[1], 0.25)
	face.clear_shape_overrides()
	face._process(0.01)
	assert(is_equal_approx(mouth[0].get_blend_shape_value(mouth[1]), 0.19))
	var meshes: Array = model.meshes.duplicate()
	model.meshes.clear()
	panel.bind(avatar)
	assert(shape.disabled and not raw.editable and lock.disabled)
	assert(mood.is_item_disabled(_mood_index(mood, "happy")))
	assert(mood.is_item_disabled(_mood_index(mood, "curious")))
	model.meshes.assign(meshes)
	model.expressions = authored
	print("Playground expression controls passed")
	quit()


func _check_materials(panel, appearance) -> void:
	var picker: OptionButton = panel.get_node("%MaterialControl")
	var lock: CheckBox = panel.get_node("%MaterialOverride")
	var slider: HSlider = panel.get_node("%MaterialWeight")
	assert(picker.item_count == 3)
	for i in picker.item_count:
		_pick(picker, i)
		var name := picker.get_item_text(i)
		lock.button_pressed = true
		slider.value = 0.65
		assert(is_equal_approx(appearance.weight(name), 0.65))
		if name == appearance.LIGHT:
			assert(appearance.controls[name].size() == 2)
			appearance.set_automatic_light(0.32)
			for binding in appearance.controls[name]:
				assert(is_equal_approx(binding.mat.get_shader_parameter("lamp"), 0.65))
		lock.button_pressed = false
		assert(not appearance.has_override(name))
		if name == appearance.LIGHT:
			assert(is_equal_approx(appearance.weight(name), 0.32))

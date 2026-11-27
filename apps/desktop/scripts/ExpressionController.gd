extends Node
## One writer combines expression, eyelids and speech on the rig's actual morph targets.

const Behavior = preload("res://scripts/AvatarBehaviorBridge.gd")
const FALLBACK := {"confused": "surprised", "curious": "surprised", "anxious": "sad",
		"soft": "relaxed", "excited": "happy"}

var emotion := "neutral"
var intensity := 1.0
var speaking := false
var voice_mouth := -1.0
var model
var _weights := {}
var _clock := 0.0
var _rng := RandomNumberGenerator.new()
var _next_blink := 0.0
var _blink_time := 1.0
var _activity := "idle"
var _overrides: Array[Dictionary] = []
var _released: Array[Dictionary] = []
var _compatible_moods: Array[String] = []


func _init() -> void:
	_next_blink = _rng.randf_range(1.5, 4.5)


func set_emotion(value: String) -> void:
	set_context(_activity, value, 1.0)


func expression_binding(feeling: String) -> String:
	if feeling == "neutral":
		return feeling
	if model == null:
		return ""
	for key in [feeling, FALLBACK.get(feeling, "")]:
		if model.expressions.get(key, []).any(func(binding): return binding[2] > 0.0):
			return key
	return ""


func _override_index(mesh: MeshInstance3D, index: int) -> int:
	for i in _overrides.size():
		if _overrides[i].mesh == mesh and _overrides[i].index == index:
			return i
	return -1


func shape_override(mesh: MeshInstance3D, index: int) -> float:
	var i := _override_index(mesh, index)
	return -1.0 if i < 0 else float(_overrides[i].weight)


func _moods_for(mesh: MeshInstance3D, index: int) -> Array[String]:
	var moods: Array[String] = []
	for key in model.expressions:
		for binding in model.expressions[key]:
			if binding[0] == mesh and binding[1] == index and binding[2] > 0.0:
				# Eyelids, visemes and other shared channels can mix with any mood.
				if key not in Behavior.EMOTIONS or key == "neutral":
					return []
				moods.append(key)
				break
	return moods


func set_shape_override(mesh: MeshInstance3D, index: int, weight: float) -> bool:
	if (model == null or not is_instance_valid(mesh) or mesh not in model.meshes
			or index < 0 or index >= mesh.get_blend_shape_count() or not is_finite(weight)):
		return false
	var i := _override_index(mesh, index)
	var original := mesh.get_blend_shape_value(index)
	if i >= 0:
		original = _overrides.pop_at(i).original
	else:
		# Several UI events may arrive before the writer's next frame.
		for released in _released:
			if released.mesh == mesh and released.index == index:
				original = released.original
				break
	_overrides.append({"mesh": mesh, "index": index, "weight": clampf(weight, 0.0, 1.0),
			"original": original, "moods": _moods_for(mesh, index)})
	_resolve_manual_moods()
	return true


func _resolve_manual_moods() -> void:
	_compatible_moods.clear()
	# Most recent edit wins. Keep other positive mood targets if the rig binds
	# them to at least one common preset. Untagged shapes stay independent.
	for i in range(_overrides.size() - 1, -1, -1):
		var entry := _overrides[i]
		if entry.weight == 0.0 or entry.moods.is_empty():
			continue
		if _compatible_moods.is_empty():
			_compatible_moods.assign(entry.moods)
			continue
		var common := _compatible_moods.filter(func(role): return role in entry.moods)
		if common.is_empty():
			_released.append(_overrides.pop_at(i))
		else:
			_compatible_moods.assign(common)


func clear_shape_override(mesh: MeshInstance3D, index: int) -> void:
	var i := _override_index(mesh, index)
	if i >= 0:
		_released.append(_overrides.pop_at(i))
		_resolve_manual_moods()


func clear_shape_overrides() -> void:
	_released.append_array(_overrides)
	_overrides.clear()
	_compatible_moods.clear()


func override_count() -> int:
	return _overrides.size()


func set_context(activity: String, feeling: String, strength: float) -> void:
	var previous_pace := _blink_interval_scale()
	_activity = activity
	intensity = clampf(strength, 0.0, 1.0) if is_finite(strength) else 0.0
	emotion = feeling
	var remaining := maxf(0.0, _next_blink - _clock)
	_next_blink = _clock + remaining * _blink_interval_scale() / previous_pace


func _blink_interval_scale() -> float:
	var scale := 1.0
	if _activity in ["thinking", "working"]:
		scale = 1.18
	if emotion in ["anxious", "surprised", "confused"]:
		scale *= lerpf(1.0, 0.72, intensity)
	elif emotion in ["sad", "relaxed", "soft"]:
		scale *= lerpf(1.0, 1.20, intensity)
	return scale


func debug_state() -> Dictionary:
	return {"emotion": emotion, "intensity": intensity, "blink": _lid_weight(),
			"next_blink_s": maxf(0.0, _next_blink - _clock)}


func _lid_weight() -> float:
	if _blink_time < 0.055:
		return smoothstep(0.0, 0.055, _blink_time)
	return 1.0 - smoothstep(0.085, 0.21, _blink_time)


func _process(delta: float) -> void:
	if model == null:
		return
	_clock += delta
	_blink_time += delta
	if _clock >= _next_blink:
		_blink_time = 0.0
		_next_blink = _clock + _rng.randf_range(2.8, 5.8) * _blink_interval_scale()
	var chosen := expression_binding(emotion)
	if chosen.is_empty():
		chosen = "neutral"
	var blink := _lid_weight()
	var blocked := 0.0
	for key in model.block_blink:
		blocked = maxf(blocked, _weights.get(key, 0.0))
	blink *= 1.0 - blocked
	var separate_lids: bool = model.expressions.get("blink", []).is_empty()
	var by_mesh := {}
	var blend := 1.0 - exp(-delta * 12.0)
	for key in model.expressions:
		var target := 0.0
		var immediate := false
		if key == "blink" or (separate_lids and key in ["blinkLeft", "blinkRight"]):
			target = blink
			immediate = true
		elif key == "aa":
			if voice_mouth >= 0.0:
				target = voice_mouth
				immediate = true
			elif speaking:
				target = 0.18 + 0.59 * absf(sin(_clock * 11.0))
		elif key == chosen:
			target = intensity * (0.58 if emotion in ["confused", "curious"] else 0.88)
		if not _compatible_moods.is_empty() and key in Behavior.EMOTIONS and key not in _compatible_moods:
			target = 0.0
			immediate = true
		var value := target if immediate else lerpf(float(_weights.get(key, 0)), target, blend)
		_weights[key] = value
		for binding in model.expressions[key]:
			var mesh: MeshInstance3D = binding[0]
			if not by_mesh.has(mesh):
				by_mesh[mesh] = {}
			var index: int = binding[1]
			by_mesh[mesh][index] = maxf(by_mesh[mesh].get(index, 0), value * binding[2])
	# Release unmapped shapes to their original values. Mapped targets immediately
	# regain the current animated value (including a running blink or viseme).
	for entry in _released:
		var values: Dictionary = by_mesh.get_or_add(entry.mesh, {})
		if not values.has(entry.index):
			values[entry.index] = entry.original
	_released.clear()
	for entry in _overrides:
		var values: Dictionary = by_mesh.get_or_add(entry.mesh, {})
		values[entry.index] = entry.weight
	for mesh: MeshInstance3D in by_mesh:
		for index in by_mesh[mesh]:
			mesh.set_blend_shape_value(index, by_mesh[mesh][index])

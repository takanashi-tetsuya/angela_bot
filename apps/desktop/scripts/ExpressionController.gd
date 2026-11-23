extends Node
## One writer combines expression, eyelids and speech on the rig's actual morph targets.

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


func _init() -> void:
	_next_blink = _rng.randf_range(1.5, 4.5)


func set_emotion(value: String) -> void:
	set_context(_activity, value, 1.0)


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
	elif emotion in ["sad", "relaxed"]:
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
	var chosen := emotion
	if not model.expressions.has(chosen):
		chosen = {"confused":"surprised", "curious":"surprised", "anxious":"sad"}.get(emotion, "neutral")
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
		var value := target if immediate else lerpf(float(_weights.get(key, 0)), target, blend)
		_weights[key] = value
		for binding in model.expressions[key]:
			var mesh: MeshInstance3D = binding[0]
			if not by_mesh.has(mesh):
				by_mesh[mesh] = {}
			var index: int = binding[1]
			by_mesh[mesh][index] = maxf(by_mesh[mesh].get(index, 0), value * binding[2])
	for mesh: MeshInstance3D in by_mesh:
		for index in by_mesh[mesh]:
			mesh.set_blend_shape_value(index, by_mesh[mesh][index])

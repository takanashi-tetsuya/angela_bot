extends Node
## Combine expression, blink and speech on the model's own morph targets.

var emotion := "neutral"
var speaking := false
var voice_mouth := -1.0
var model
var _weights := {}
var _clock := 0.0
var _next_blink := 2.7
var _blink_time := 1.0


func set_emotion(value: String) -> void:
	if value in ["neutral", "happy", "sad", "angry", "surprised", "confused"]:
		emotion = value


func _process(delta: float) -> void:
	if model == null:
		return
	_clock += delta
	_blink_time += delta
	if _clock >= _next_blink:
		_blink_time = 0
		_next_blink = _clock + randf_range(2.5, 5.0)
	var blink := sin(PI * clampf(_blink_time / 0.18, 0, 1))
	var chosen := emotion
	if chosen == "confused" and not model.expressions.has(chosen):
		chosen = "surprised"
	var by_mesh := {}
	var blend := 1.0 - exp(-delta * 12.0)
	for key in model.expressions:
		var target := 0.0
		if key == chosen:
			target = 0.58 if emotion == "confused" else 0.88
		elif key == "blink":
			target = blink
			if chosen == "happy" and model.block_blink.has(chosen):
				target *= 1.0 - float(_weights.get(chosen, 0))
		elif key == "aa":
			if voice_mouth >= 0.0:
				target = voice_mouth
			elif speaking:
				target = 0.18 + 0.59 * absf(sin(_clock * 11.0))
		var value := lerpf(float(_weights.get(key, 0)), target, blend) if key != "blink" else target
		if key == "aa" and voice_mouth >= 0.0:
			value = target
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

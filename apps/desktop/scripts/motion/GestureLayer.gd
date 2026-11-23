extends RefCounted
## A filtered native OneShot. Direct replacement delegates outgoing pose decay to the compositor.

var direct := true
var playing := ""
var strength := 1.0
var suspended: Array[Dictionary] = []
var _pending := ""
var _tree: AnimationTree
var _catalog
var _clip: AnimationNodeAnimation
var _shot: AnimationNodeOneShot
var _prefix: String
var _paths: Array[NodePath] = []
var _entry_position := 0.0
var _release_level := 1.0


func setup(name: String, tree: AnimationTree, graph: AnimationNodeBlendTree, catalog, input: String) -> String:
	_tree = tree
	_catalog = catalog
	_prefix = "parameters/" + name
	_clip = AnimationNodeAnimation.new()
	_clip.animation = "idle"
	_shot = AnimationNodeOneShot.new()
	_shot.filter_enabled = true
	graph.add_node(name + "Clip", _clip)
	graph.add_node(name + "Seek", AnimationNodeTimeSeek.new())
	graph.add_node(name + "Shot", _shot)
	graph.connect_node(name + "Seek", 0, name + "Clip")
	graph.connect_node(name + "Shot", 0, input)
	graph.connect_node(name + "Shot", 1, name + "Seek")
	return name + "Shot"


func accepts(id: String) -> bool:
	var incumbent := _pending if not _pending.is_empty() else playing
	return incumbent.is_empty() or _catalog.entries[id].priority > _catalog.entries[incumbent].priority


func position() -> float:
	return float(_tree.get(_prefix + "Clip/current_position")) if not playing.is_empty() else 0.0


func request(id: String, entry := 0.0, resume := true) -> void:
	if playing.is_empty():
		_start(id, entry)
		return
	if direct:
		if resume and position() < _catalog.entries[playing].duration - _shot.fadeout_time:
			suspended.append({"id":playing, "position":position()})
		elif not resume:
			suspended.clear()
		_pending = ""
		# FIRE on an active native OneShot retains the outgoing take's timers.
		# Consume ABORT before replacing its clip/filter. The compositor restores
		# the last visible pose after this zero-time graph evaluation.
		_tree.set(_prefix + "Shot/request", AnimationNodeOneShot.ONE_SHOT_REQUEST_ABORT)
		_tree.advance(0.0)
		_start(id, entry)
		return
	if not resume:
		suspended.clear()
	if _pending.is_empty():
		# Capture the outgoing clip's phase, before the compositor fades it away.
		var position := float(_tree.get(_prefix + "Clip/current_position"))
		if resume and position < _catalog.entries[playing].duration - _shot.fadeout_time:
			suspended.append({"id":playing, "position":position})
		_fade_out()
	_pending = id


func _start(id: String, position: float) -> void:
	var spec = _catalog.entries[id]
	for path in _paths:
		_shot.set_filter_path(path, false)
	_paths.clear()
	for role in spec.mask:
		if _catalog.tracks_by_role.has(role) and spec.tracks.has(role):
			var path: NodePath = _catalog.tracks_by_role[role]
			_shot.set_filter_path(path, true)
			_paths.append(path)
	_shot.fadeout_time = spec.fade
	_clip.animation = id
	playing = id
	_entry_position = position
	_release_level = 1.0
	# Godot evaluates OneShot's fade curve directly as the filtered track weight.
	# Span the whole take so its hold can also have a user-adjustable weight.
	_shot.fadein_time = spec.duration - position + spec.fade
	_update_curves()
	_tree.set(_prefix + "Seek/seek_request", position)
	_tree.set(_prefix + "Shot/request", AnimationNodeOneShot.ONE_SHOT_REQUEST_FIRE)


func update(base: String) -> void:
	if playing.is_empty():
		return
	if _tree.get(_prefix + "Shot/request") != AnimationNodeOneShot.ONE_SHOT_REQUEST_NONE:
		return
	# "active" includes the outgoing fade. Replacing its mask earlier would pop.
	if _tree.get(_prefix + "Shot/active"):
		return
	playing = ""
	if not _pending.is_empty():
		var id := _pending
		_pending = ""
		if _allowed(id, base):
			_start(id, 0.0)
			return
	while not suspended.is_empty():
		var previous: Dictionary = suspended.pop_back()
		if _allowed(previous.id, base):
			_start(previous.id, previous.position)
			return


func on_base_changed(base: String) -> void:
	if not _pending.is_empty() and not _allowed(_pending, base):
		_pending = ""
	if not playing.is_empty() and not _allowed(playing, base):
		_fade_out()


func _allowed(id: String, base: String) -> bool:
	var states: Array = _catalog.entries[id].states
	return states.is_empty() or base in states


func cancel_id(id: String) -> void:
	if _pending == id:
		_pending = ""
	suspended = suspended.filter(func(entry): return entry.id != id)
	if playing == id:
		_fade_out()


func cancel() -> void:
	suspended.clear()
	_pending = ""
	if not playing.is_empty():
		_fade_out()


func _fade_out() -> void:
	if _tree.get(_prefix + "Shot/active") and not _tree.get(_prefix + "Shot/internal_active"):
		return
	_release_level = _envelope_at(float(_tree.get(_prefix + "Clip/current_position")))
	_update_release_curve()
	_tree.set(_prefix + "Shot/request", AnimationNodeOneShot.ONE_SHOT_REQUEST_FADE_OUT)


func set_strength(value: float) -> void:
	strength = value
	if not playing.is_empty():
		_update_curves()


func _envelope_at(position: float) -> float:
	var spec = _catalog.entries[playing]
	var attack: float = 1.0 if direct else (position - _entry_position) / spec.fade
	return clampf(minf(attack, (spec.duration - position) / spec.fade), 0.0, 1.0)


func _update_curves() -> void:
	var spec = _catalog.entries[playing]
	var remaining: float = spec.duration - _entry_position
	var ramp: float = minf(spec.fade, remaining / 2.0)
	var curve := Curve.new()
	var peak := strength * _envelope_at(_entry_position + ramp)
	_add_linear_point(curve, 0.0, strength if direct else 0.0)
	_add_linear_point(curve, ramp / _shot.fadein_time, peak)
	if remaining > 2.0 * ramp:
		_add_linear_point(curve, (remaining - ramp) / _shot.fadein_time, peak)
	_add_linear_point(curve, remaining / _shot.fadein_time, 0.0)
	_shot.fadein_curve = curve
	_update_release_curve()


func _update_release_curve() -> void:
	var curve := Curve.new()
	# Godot samples fade-out as 1 - curve(1 - remaining / duration).
	_add_linear_point(curve, 0.0, 1.0 - strength * _release_level)
	_add_linear_point(curve, 1.0, 1.0)
	_shot.fadeout_curve = curve


func _add_linear_point(curve: Curve, time: float, gain: float) -> void:
	curve.add_point(Vector2(time, gain), 0.0, 0.0, Curve.TANGENT_LINEAR, Curve.TANGENT_LINEAR)


func weight() -> float:
	if playing.is_empty() or not _tree.get(_prefix + "Shot/active"):
		return 0.0
	if not _tree.get(_prefix + "Shot/internal_active"):
		var remaining: float = _tree.get(_prefix + "Shot/fade_out_remaining")
		return strength * _release_level * clampf(remaining / _shot.fadeout_time, 0.0, 1.0)
	var remaining: float = _tree.get(_prefix + "Shot/fade_in_remaining")
	return _shot.fadein_curve.sample(1.0 - remaining / _shot.fadein_time)

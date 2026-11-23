extends RefCounted
## One filtered OneShot lane. Finish the outgoing fade before changing its mask or clip.

var playing := ""
var suspended: Array[Dictionary] = []
var _pending := ""
var _tree: AnimationTree
var _catalog
var _clip: AnimationNodeAnimation
var _shot: AnimationNodeOneShot
var _prefix: String
var _paths: Array[NodePath] = []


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


func request(id: String) -> bool:
	if playing.is_empty():
		_start(id, 0.0)
		return true
	var incumbent: String = _pending if not _pending.is_empty() else playing
	if _catalog.entries[id].priority <= _catalog.entries[incumbent].priority:
		return false
	if _pending.is_empty():
		# Capture the outgoing clip's phase, before the compositor fades it away.
		var position := float(_tree.get(_prefix + "Clip/current_position"))
		if position < _catalog.entries[playing].duration - _shot.fadeout_time:
			suspended.append({"id":playing, "position":position})
		_fade_out()
	_pending = id
	return true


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
	_shot.fadein_time = spec.fade
	_shot.fadeout_time = spec.fade
	_clip.animation = id
	playing = id
	_tree.set(_prefix + "Seek/seek_request", position)
	_tree.set(_prefix + "Shot/request", AnimationNodeOneShot.ONE_SHOT_REQUEST_FIRE)


func update(base: String) -> void:
	if playing.is_empty():
		return
	if _tree.get(_prefix + "Shot/request") != AnimationNodeOneShot.ONE_SHOT_REQUEST_NONE:
		return
	if _tree.get(_prefix + "Shot/internal_active"):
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
	_tree.set(_prefix + "Shot/request", AnimationNodeOneShot.ONE_SHOT_REQUEST_FADE_OUT)


func weight() -> float:
	if playing.is_empty() or not _tree.get(_prefix + "Shot/internal_active"):
		return 0.0
	var fade_in: float = _tree.get(_prefix + "Shot/fade_in_remaining")
	var fade_out: float = _tree.get(_prefix + "Shot/fade_out_remaining")
	var position: float = _tree.get(_prefix + "Clip/current_position")
	var length: float = _catalog.entries[playing].duration
	var gain := 1.0 - maxf(0.0, fade_in) / _shot.fadein_time
	if fade_out >= 0.0 and not _tree.get(_prefix + "Shot/active"):
		gain = minf(gain, fade_out / _shot.fadeout_time)
	return clampf(minf(gain, (length - position) / _shot.fadeout_time), 0.0, 1.0)

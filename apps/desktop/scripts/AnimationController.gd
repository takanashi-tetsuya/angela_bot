extends AnimationPlayer
## Public entry point for base poses, interruptible gestures and live animation diagnostics.

const ACTIONS := ["idle", "walk", "think", "speak", "work", "remind", "confused"]
const Library = preload("res://scripts/motion/MotionLibrary.gd")
const Composer = preload("res://scripts/motion/MotionComposer.gd")

var action := "idle"
var playback: AnimationNodeStateMachinePlayback
var catalog := Library.new()
var composer := Composer.new()
var _tree: AnimationTree
var _cooldown_until := {}
var _transport_enabled := false
var _playing := true
var _speed := 1.0
var _loop := true
var _transition := -1.0


func setup(model, tree: AnimationTree) -> void:
	_tree = tree
	catalog.setup(model, get_node(root_node).get_path_to(model.skeleton))
	add_animation_library("", catalog.animations)
	# Skin the first visible frame while Godot links the new library to the tree.
	play("idle")
	advance(0.0)
	stop(true)
	composer.setup(tree, catalog)
	playback = composer.playback


func has_base(id: String) -> bool:
	return catalog.entries.has(id) and catalog.entries[id].layer == "base"


func set_action(value: String) -> void:
	if playback and has_base(value) and action != value:
		action = value
		composer.set_base(value)


## Optional manual clock. Desktop events keep using Godot's automatic clock.
func enable_transport() -> void:
	if _transport_enabled or not playback:
		return
	_transport_enabled = true
	_tree.callback_mode_process = AnimationMixer.ANIMATION_CALLBACK_MODE_PROCESS_MANUAL
	playback.start(action)
	_tree.advance(0.0)


func play_base(id: String) -> bool:
	if not has_base(id):
		return false
	enable_transport()
	if id != action:
		set_action(id)
		_tree.advance(0.0)
	elif not _loop and is_equal_approx(playback.get_current_play_position(), catalog.entries[id].duration):
		seek_base(0.0)
	_playing = true
	_tree.set("parameters/BaseSpeed/scale", 1.0)
	return true


func pause_base() -> void:
	_playing = false
	_tree.set("parameters/BaseSpeed/scale", 0.0)


func stop_base() -> void:
	pause_base()
	# Resetting the current state also clears an unfinished incoming crossfade.
	playback.start(action)
	seek_base(0.0)


func seek_base(seconds: float) -> void:
	_tree.set("parameters/BaseSeek/seek_request", clampf(seconds, 0.0, catalog.entries[action].duration))
	_tree.advance(0.0)


func set_playback_speed(ratio: float) -> void:
	_speed = clampf(ratio, 0.1, 3.0)


func set_looping(enabled: bool) -> void:
	_loop = enabled
	for id: String in catalog.entries:
		if has_base(id):
			var clip := get_animation(id)
			clip.loop_mode = Animation.LOOP_LINEAR if enabled else Animation.LOOP_NONE


## Negative restores each pair's authored transition duration.
func set_transition_duration(seconds: float) -> void:
	_transition = -1.0 if seconds < 0.0 else clampf(seconds, 0.0, 2.0)
	composer.set_transition_duration(_transition, catalog)


func set_layer_strength(layer: String, value: float) -> void:
	if composer.lanes.has(layer):
		composer.lanes[layer].set_strength(clampf(value, 0.0, 1.0))
		if _transport_enabled:
			_tree.advance(0.0)


func transport_state() -> Dictionary:
	return {"base":action, "playing":_playing, "position":playback.get_current_play_position(),
			"duration":catalog.entries[action].duration, "speed":_speed, "loop":_loop,
			"transition":_transition, "strength":{"upper":composer.lanes.upper.strength, "head":composer.lanes.head.strength}}


func play_gesture(id: String) -> bool:
	if not gesture_blocker(id).is_empty():
		return false
	var spec = catalog.entries[id]
	composer.lanes[spec.layer].request(id)
	_cooldown_until[id] = Time.get_ticks_msec() + roundi(1000.0 * spec.cooldown)
	return true


func gesture_blocker(id: String) -> String:
	if not catalog.entries.has(id):
		return "unknown"
	var spec = catalog.entries[id]
	if spec.layer == "base":
		return "unknown"
	if not spec.states.is_empty() and action not in spec.states:
		return "state"
	if Time.get_ticks_msec() < _cooldown_until.get(id, 0):
		return "cooldown"
	if not composer.lanes[spec.layer].accepts(id):
		return "priority"
	return ""


func cancel_gesture(id: String) -> void:
	if catalog.entries.has(id):
		var lane: String = catalog.entries[id].layer
		if composer.lanes.has(lane):
			composer.lanes[lane].cancel_id(id)


func cancel_gestures() -> void:
	for lane in composer.lanes.values():
		lane.cancel()


func _process(delta: float) -> void:
	if _tree and _tree.active:
		if _transport_enabled:
			_tree.advance(delta * _speed)
			if _playing and not _loop and playback.get_current_play_position() >= catalog.entries[action].duration - 0.00001:
				pause_base()
		for lane in composer.lanes.values():
			lane.update(action)


func has_gesture() -> bool:
	return not composer.lanes.upper.playing.is_empty() or not composer.lanes.head.playing.is_empty()


func layer_weight(layer: String) -> float:
	if composer.lanes.has(layer):
		return composer.lanes[layer].weight()
	return 0.0


func snapshot() -> Dictionary:
	var available := {"base":[], "upper":[], "head":[]}
	for id in catalog.entries:
		available[catalog.entries[id].layer].append(id)
	var cooldowns := {}
	var now := Time.get_ticks_msec()
	for id in _cooldown_until:
		if _cooldown_until[id] > now:
			cooldowns[id] = (_cooldown_until[id] - now) / 1000.0
	var gestures := {}
	var fade_length := playback.get_fading_length() if playback else 0.0
	var base_weight := clampf(playback.get_fading_position() / fade_length, 0.0, 1.0) if fade_length > 0.0 else 1.0
	var weights := {"base":base_weight}
	var suspended := {}
	for layer: String in composer.lanes:
		var lane = composer.lanes[layer]
		gestures[layer] = lane.playing
		weights[layer] = lane.weight()
		suspended[layer] = lane.suspended.map(func(entry): return entry.id)
	return {"base":action, "base_from":String(playback.get_fading_from_node()) if playback else "",
			"gestures":gestures, "weights":weights, "suspended":suspended, "cooldowns":cooldowns,
			"available":available}

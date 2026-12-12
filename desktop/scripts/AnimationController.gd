extends AnimationPlayer
## Public entry point for base poses, interruptible gestures and live animation diagnostics.

const ACTIONS := ["idle", "walk", "think", "speak", "work", "remind", "confused"]
const Library = preload("res://scripts/motion/MotionLibrary.gd")
const Composer = preload("res://scripts/motion/MotionComposer.gd")

const Transition = preload("res://scripts/motion/PoseTransition.gd")
const Selector = preload("res://scripts/motion/PoseSelector.gd")
const Gait = preload("res://scripts/motion/DesktopGait.gd")

var transition := Transition.new()
var selector := Selector.new()
var desktop_gait := Gait.new()
var _external_clock := false
var _clock := 0.0
var _base_from := ""
var _base_previous_contacts: Array = []
var _base_age := 0.0
var _base_duration := 0.0
var _animated_roles: Array = []

var action := "idle"
var playback: AnimationNodeStateMachinePlayback
var catalog := Library.new()
var composer := Composer.new()
var _tree: AnimationTree
var _cooldown_until := {}
var _take_numbers := {}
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
	_external_clock = tree.callback_mode_process == AnimationMixer.ANIMATION_CALLBACK_MODE_PROCESS_MANUAL
	tree.callback_mode_process = AnimationMixer.ANIMATION_CALLBACK_MODE_PROCESS_MANUAL
	tree.advance(0.0)
	var roles := {}
	for spec in catalog.entries.values():
		roles.merge(spec.tracks)
	_animated_roles = roles.keys()
	transition.setup(model, _animated_roles)


func has_base(id: String) -> bool:
	return catalog.entries.has(id) and catalog.entries[id].layer == "base"


func set_action(value: String) -> void:
	if playback and has_base(value) and action != value:
		_base_previous_contacts = contacts()
		_base_from = action
		action = value
		_base_age = 0.0
		_base_duration = _fade_time(maxf(catalog.entries[_base_from].fade, catalog.entries[action].fade))
		composer.set_base(value, transition.enabled)
		if transition.enabled:
			_tree.advance(0.0)
			transition.begin(_animated_roles, _base_duration, _base_from, true)
			_base_duration = transition.last_settle_time


## Enable interactive transport on the same explicit mixer clock used by the desktop.
func enable_transport() -> void:
	if _transport_enabled or not playback:
		return
	_transport_enabled = true
	_tree.callback_mode_process = AnimationMixer.ANIMATION_CALLBACK_MODE_PROCESS_MANUAL
	_external_clock = false


func play_base(id: String) -> bool:
	if not has_base(id):
		return false
	enable_transport()
	if id != action:
		set_action(id)
		if not transition.enabled:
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
	transition.reset()
	_base_from = ""


func set_playback_speed(ratio: float) -> void:
	_speed = clampf(ratio, 0.1, 3.0)


func set_native_walking(value: bool) -> void:
	if value:
		desktop_gait.begin()
	else:
		desktop_gait.end()
	if _tree:
		_tree.set("parameters/BaseSpeed/scale", 0.0 if value or not _playing else 1.0)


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
			transition.apply_at_current_time()


func transport_state() -> Dictionary:
	return {"base":action, "playing":_playing, "position":playback.get_current_play_position(),
			"duration":catalog.entries[action].duration, "speed":_speed, "loop":_loop,
			"transition":_transition, "strength":{"upper":composer.lanes.upper.strength, "head":composer.lanes.head.strength}}


func play_gesture(id: String) -> bool:
	if not gesture_blocker(id).is_empty():
		return false
	var spec = catalog.entries[id]
	_start_gesture(spec, 0.0, true, "explicit")
	return true


func gesture_blocker(id: String, check_priority := true) -> String:
	if not catalog.entries.has(id):
		return "unknown"
	var spec = catalog.entries[id]
	if spec.layer == "base":
		return "unknown"
	if not spec.states.is_empty() and action not in spec.states:
		return "state"
	if _excluded(spec):
		return "exclusive"
	if not supports_contacts(spec.requires_contacts):
		return "contact"
	if _clock < _cooldown_until.get(id, 0.0):
		return "cooldown"
	if check_priority and not composer.lanes[spec.layer].accepts(id):
		return "priority"
	return ""


func _fade_time(authored: float) -> float:
	return authored if _transition < 0.0 else _transition


func set_inertialization(enabled: bool) -> void:
	if transition.enabled == enabled:
		return
	transition.enabled = enabled
	for lane in composer.lanes.values():
		lane.direct = enabled
	# In-flight offsets still finish their finite decay when A/B mode is toggled.


func _excluded(spec) -> bool:
	for name in composer.lanes:
		var current: String = composer.lanes[name].playing
		if name != spec.layer and not current.is_empty() and (current in spec.excludes or spec.id in catalog.entries[current].excludes):
			return true
	return false


func contacts() -> Array:
	var active: Array = catalog.entries[action].contacts_at(playback.get_current_play_position()).filter(func(role): return catalog.tracks_by_role.has(role))
	if not _base_from.is_empty():
		active = active.filter(func(role): return role in _base_previous_contacts)
	for lane in composer.lanes.values():
		if lane.playing.is_empty() or lane.weight() < 0.5:
			continue
		for role in catalog.entries[lane.playing].contacts_at(lane.position()):
			if catalog.tracks_by_role.has(role) and role not in active:
				active.append(role)
	return active


func supports_contacts(required: Array) -> bool:
	if required.is_empty():
		return true
	var available := contacts()
	for role in required:
		if role not in available:
			return false
	return true


func _start_gesture(spec, entry: float, resume: bool, reason: String) -> void:
	var lane = composer.lanes[spec.layer]
	var previous: String = lane.playing
	lane.request(spec.id, entry, resume)
	_take_numbers[spec.id] = take_number(spec.id) + 1
	if transition.enabled:
		_capture_gesture(previous, spec.id)
	selector.record(spec, _clock, reason)
	_cooldown_until[spec.id] = _clock + spec.cooldown


## Distinguishes this performance from a later request for the same clip.
func take_number(id: String) -> int:
	return _take_numbers.get(id, 0)


func _capture_gesture(previous: String, id: String) -> void:
	var spec = catalog.entries[id]
	var affected: Array = spec.mask.duplicate()
	if not previous.is_empty():
		for role in catalog.entries[previous].mask:
			if role not in affected:
				affected.append(role)
	_tree.advance(0.0)
	transition.begin(affected, _fade_time(spec.fade), previous if not previous.is_empty() else action, false)


## Explicit take replacement for live direction. Simulation cues have their own arbitration.
func redirect_gesture(id: String) -> bool:
	var blocker := gesture_blocker(id, false)
	if blocker not in ["", "cooldown"]:
		return false
	var spec = catalog.entries[id]
	var start := selector.best_entry(spec, transition)
	_start_gesture(spec, start.time if transition.enabled else 0.0, false, "explicit")
	return true


func choose_gesture(intent: String, emotion: String, required: Array = []) -> String:
	return selector.rank(intent, emotion, required, self, _clock)


func gesture_lead(id: String, explicit := false) -> float:
	if not catalog.entries.has(id):
		return 0.0
	var start := selector.entry if id == selector.chosen and transition.enabled else 0.0
	if explicit and transition.enabled:
		start = selector.best_entry(catalog.entries[id], transition).time
	return maxf(0.0, catalog.entries[id].stroke_peak_seconds() - start)


func cue_gesture(id: String) -> bool:
	if id.is_empty() or id != selector.chosen or not gesture_blocker(id, false).is_empty():
		return false
	var spec = catalog.entries[id]
	if not supports_contacts(selector.required_contacts) or not selector.may_interrupt(spec, self, _clock):
		return false
	_start_gesture(spec, selector.entry if transition.enabled else 0.0, false, selector.intent)
	return true


func cancel_gesture(id: String) -> void:
	if catalog.entries.has(id):
		var lane: String = catalog.entries[id].layer
		if composer.lanes.has(lane):
			composer.lanes[lane].cancel_id(id)


func cancel_gestures() -> void:
	for lane in composer.lanes.values():
		lane.cancel()


func _process(delta: float) -> void:
	if not _tree or not _tree.active:
		return
	var dt := clampf(delta, 0.0, 0.25) * _speed
	if desktop_gait.active and action == "walk":
		_tree.set("parameters/BaseSpeed/scale", desktop_gait.base_speed(dt))
	_clock += dt
	if not _external_clock:
		_tree.advance(dt)
	transition.advance(dt)
	_base_age += dt
	if _base_age >= _base_duration:
		_base_from = ""
	if _transport_enabled and _playing and not _loop and playback.get_current_play_position() >= catalog.entries[action].duration - 0.00001:
		pause_base()
	for lane in composer.lanes.values():
		var previous: String = lane.playing
		lane.update(action)
		if transition.enabled and previous != lane.playing and not lane.playing.is_empty():
			_capture_gesture(previous, lane.playing)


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
	var now := _clock
	for id in _cooldown_until:
		if _cooldown_until[id] > now:
			cooldowns[id] = _cooldown_until[id] - now
	var gestures := {}
	var fade_length := playback.get_fading_length() if playback else 0.0
	var base_weight := clampf(playback.get_fading_position() / fade_length, 0.0, 1.0) if fade_length > 0.0 else 1.0
	if transition.enabled and not _base_from.is_empty() and _base_duration > 0.0:
		base_weight = clampf(_base_age / _base_duration, 0.0, 1.0)
	var weights := {"base":base_weight}
	var phases := {"base":catalog.entries[action].phase_at(playback.get_current_play_position())}
	var suspended := {}
	for layer: String in composer.lanes:
		var lane = composer.lanes[layer]
		gestures[layer] = lane.playing
		phases[layer] = "" if lane.playing.is_empty() else catalog.entries[lane.playing].phase_at(lane.position())
		weights[layer] = lane.weight()
		suspended[layer] = lane.suspended.map(func(entry): return entry.id)
	return {"base":action, "base_from":_base_from if transition.enabled else String(playback.get_fading_from_node()),
			"phases":phases, "contacts":contacts(), "transition":transition.snapshot(),
			"selection":{"intent":selector.intent, "chosen":selector.chosen, "entry":selector.entry, "candidates":selector.candidates},
			"gestures":gestures, "weights":weights, "suspended":suspended, "cooldowns":cooldowns,
			"available":available}

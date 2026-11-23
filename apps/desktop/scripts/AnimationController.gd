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


func play_gesture(id: String) -> bool:
	if not catalog.entries.has(id):
		return false
	var spec = catalog.entries[id]
	if spec.layer == "base" or (not spec.states.is_empty() and action not in spec.states):
		return false
	var now := Time.get_ticks_msec()
	if now < _cooldown_until.get(id, 0) or not composer.lanes[spec.layer].request(id):
		return false
	_cooldown_until[id] = now + roundi(1000.0 * spec.cooldown)
	return true


func cancel_gesture(id: String) -> void:
	if catalog.entries.has(id):
		var lane: String = catalog.entries[id].layer
		if composer.lanes.has(lane):
			composer.lanes[lane].cancel_id(id)


func cancel_gestures() -> void:
	for lane in composer.lanes.values():
		lane.cancel()


func _process(_delta: float) -> void:
	if _tree and _tree.active:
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

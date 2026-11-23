extends RefCounted
## A linear scan of this small library's authored preparation samples. All distances
## are target-rig local rotation (radians) and angular velocity (radians/second).
const REGION_WEIGHTS := {"leftUpperArm":1.5, "rightUpperArm":1.5, "leftLowerArm":1.15, "rightLowerArm":1.15,
		"leftHand":0.65, "rightHand":0.65, "head":1.2}
var chosen := ""
var entry := 0.0
var intent := ""
var candidates := {}
var required_contacts: Array = []
var _recent := {}
var _active_intent := {}
var _started := {}


func best_entry(spec, history) -> Dictionary:
	var best := {"time":0.0, "distance":INF}
	for sample in spec.entry_features:
		var sum := 0.0
		var weights := 0.0
		for role in sample.rotations:
			var weight: float = REGION_WEIGHTS.get(role, 1.0)
			var angle: float = history.local_rotation(role).angle_to(sample.rotations[role])
			var velocity: float = history.angular_velocity(role).distance_to(sample.velocities[role])
			sum += weight * (angle * angle + 0.012 * minf(velocity, 12.0) ** 2)
			weights += weight
		var distance := sum / maxf(weights, 0.001)
		if distance < best.distance:
			best = {"time":sample.time, "distance":distance}
	return best


func rank(new_intent: String, emotion: String, contacts: Array, motion, clock: float) -> String:
	chosen = ""
	entry = 0.0
	required_contacts = contacts.duplicate()
	intent = new_intent
	candidates.clear()
	var highest := -INF
	for id: String in motion.catalog.entries:
		var spec = motion.catalog.entries[id]
		if spec.layer == "base" or new_intent not in spec.semantics:
			continue
		if not motion.supports_contacts(contacts) or not may_interrupt(spec, motion, clock):
			continue
		if not motion.gesture_blocker(id, false).is_empty():
			continue
		var match_pose := best_entry(spec, motion.transition)
		var repeat_cost := clampf(1.0 - (clock - float(_recent.get(id, -60.0))) / 18.0, 0.0, 1.0)
		var score: float = 2.0 - match_pose.distance - 0.8 * repeat_cost
		if emotion in spec.emotions:
			score += 0.32
		candidates[id] = {"score":score, "entry":match_pose.time, "pose_cost":match_pose.distance}
		if score > highest:
			chosen = id
			entry = match_pose.time
			highest = score
	return chosen


func may_interrupt(spec, motion, clock: float) -> bool:
	var lane = motion.composer.lanes[spec.layer]
	var incumbent: String = lane.playing
	if incumbent.is_empty():
		return true
	if incumbent == spec.id:
		return false
	var old = motion.catalog.entries[incumbent]
	var previous_intent: String = _active_intent.get(spec.layer, "explicit")
	if previous_intent == "beat" and intent != "beat":
		return true
	if intent == "beat" and previous_intent != "beat":
		return false
	if clock - float(_started.get(spec.layer, -60.0)) < old.minimum_hold or not old.interruptible_at(lane.position()):
		return false
	# Equal-importance cues hold the current take through its stroke to prevent chatter.
	return spec.priority >= old.priority + 5 or old.phase_at(lane.position()) in ["hold", "recover"]


func record(spec, clock: float, reason: String) -> void:
	_started[spec.layer] = clock
	_active_intent[spec.layer] = reason
	_recent[spec.id] = clock

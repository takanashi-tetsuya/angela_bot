extends RefCounted
## A data-only motion. Tracks use VRM humanoid roles, seconds and anatomical axes.

const UPPER := ["chest", "spine", "upperChest", "leftShoulder", "rightShoulder",
		"leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm", "leftHand", "rightHand"]
const HEAD := ["neck", "head"]

var id: String
var layer: String
var duration: float
var fade: float
var priority: int
var cooldown: float
var states: Array
var mask: Array
var tracks: Dictionary
var hips_height: Array
var quaternion_keys: bool
var semantics: Array
var emotions: Array
var requires_contacts: Array
var contacts: Array
var contact_windows: Dictionary
var excludes: Array
var interrupt_windows: Array
var phases: Array
var minimum_hold: float
var loop_seam: float
# Entry samples and exit signature are generated from the target rig's retargeted clip.
var entry_features: Array[Dictionary] = []
var exit_features: Dictionary = {}


func read(data: Dictionary) -> bool:
	if not _valid_id(data.get("id")) or data.get("layer") not in ["base", "upper", "head"]:
		return false
	if not _number(data.get("duration"), 0.08, 180.0):
		return false
	id = data.id
	layer = data.layer
	duration = data.duration
	if (not _number(data.get("fade", 0.18), 0.02, 2.0)
			or not _number(data.get("priority", 10), 0, 100)
			or not _number(data.get("cooldown", 0), 0, 3600)):
		return false
	fade = minf(data.get("fade", 0.18), duration * 0.45)
	priority = int(data.get("priority", 10))
	cooldown = data.get("cooldown", 0)
	if not data.get("states", []) is Array or not data.get("mask", []) is Array:
		return false
	states = data.get("states", [])
	mask = data.get("mask", [])
	for state in states:
		if not _valid_id(state):
			return false
	for role in mask:
		if not role is String or (layer == "upper" and role not in UPPER) or (layer == "head" and role not in HEAD):
			return false
	if data.get("rotation_space", "anatomical_euler") not in ["anatomical_euler", "anatomical_quaternion"]:
		return false
	quaternion_keys = data.get("rotation_space") == "anatomical_quaternion"
	if not data.get("tracks") is Dictionary or data.tracks.size() > 64:
		return false
	tracks = data.tracks
	if layer != "base" and (mask.is_empty() or tracks.is_empty()):
		return false
	for role in tracks:
		if not role is String or ((layer != "base" or not mask.is_empty()) and role not in mask):
			return false
		if not _valid_keys(tracks[role], 5 if quaternion_keys else 4):
			return false
	if not data.get("hips_height", []) is Array:
		return false
	hips_height = data.get("hips_height", [])
	if not hips_height.is_empty() and (layer != "base" or not _valid_keys(hips_height, 2)):
		return false
	return _read_performance(data)


func _read_performance(data: Dictionary) -> bool:
	if not _number(data.get("loop_seam", 0.0), 0.0, minf(0.5, duration * 0.25)):
		return false
	loop_seam = data.get("loop_seam", 0.0)
	if loop_seam > 0.0 and layer != "base":
		return false
	for field in ["semantics", "emotions", "excludes"]:
		var tags: Variant = data.get(field, [])
		if not tags is Array or tags.size() > 32 or not tags.all(_valid_id):
			return false
		set(field, tags)
	if not data.get("contacts", []) is Array or not data.get("requires_contacts", []) is Array or not data.get("contact_windows", {}) is Dictionary:
		return false
	contacts = data.get("contacts", [])
	requires_contacts = data.get("requires_contacts", [])
	contact_windows = data.get("contact_windows", {})
	for role in contacts + requires_contacts + contact_windows.keys():
		if role not in ["leftFoot", "rightFoot", "leftHand", "rightHand"]:
			return false
	for role in contact_windows:
		if not _windows_valid(contact_windows[role]):
			return false
	var windows: Variant = data.get("interrupt_windows", [[0.0, 1.0]])
	if not _windows_valid(windows):
		return false
	interrupt_windows = windows
	var markers: Variant = data.get("phases", [0.20, 0.35, 0.65])
	if not markers is Array or markers.size() != 3:
		return false
	var previous := 0.0
	for marker in markers:
		# All four phases need time. Target following uses the first and last
		# spans as ramps, and matched entry samples must precede the stroke.
		if not _number(marker, 0.0, 1.0) or marker <= previous or marker >= 1.0:
			return false
		previous = marker
	phases = markers
	if not _number(data.get("minimum_hold", minf(0.16, duration)), 0.0, duration):
		return false
	minimum_hold = data.get("minimum_hold", minf(0.16, duration))
	return true


func _windows_valid(windows: Variant) -> bool:
	if not windows is Array or windows.size() > 32:
		return false
	var previous := 0.0
	for pair in windows:
		if not pair is Array or pair.size() != 2 or not _number(pair[0], previous, 1.0) or not _number(pair[1], pair[0], 1.0):
			return false
		previous = pair[1]
	return true


func interruptible_at(seconds: float) -> bool:
	var fraction := clampf(seconds / duration, 0.0, 1.0)
	return interrupt_windows.any(func(window): return fraction >= window[0] and fraction <= window[1])


func contacts_at(seconds: float) -> Array:
	var result := contacts.duplicate()
	var fraction := clampf(seconds / duration, 0.0, 1.0)
	for role in contact_windows:
		for window in contact_windows[role]:
			if fraction >= window[0] and fraction <= window[1] and role not in result:
				result.append(role)
				break
	return result


func stroke_peak_seconds() -> float:
	return duration * float(phases[1])


func phase_at(seconds: float) -> String:
	var fraction := seconds / duration
	if fraction < phases[0]: return "prepare"
	if fraction < phases[1]: return "stroke"
	if fraction < phases[2]: return "hold"
	return "recover"


func _valid_keys(keys: Variant, width: int) -> bool:
	if not keys is Array or keys.is_empty() or keys.size() > 8192:
		return false
	var last := -1.0
	for key in keys:
		if not key is Array or key.size() != width or not _number(key[0], 0.0, duration) or key[0] <= last:
			return false
		last = key[0]
		var limit := 360.0 if width == 4 else 1.001
		for component in range(1, width):
			if not _number(key[component], -limit, limit):
				return false
		if width == 5 and absf(Quaternion(key[1], key[2], key[3], key[4]).length_squared() - 1.0) > 0.02:
			return false
	return true


static func _valid_id(value: Variant) -> bool:
	if not value is String or value.length() > 48 or not value.is_valid_ascii_identifier() or value != value.to_lower():
		return false
	return value.unicode_at(0) >= 97 and value.unicode_at(0) <= 122


static func _number(value: Variant, minimum: float, maximum: float) -> bool:
	return (value is float or value is int) and is_finite(value) and value >= minimum and value <= maximum

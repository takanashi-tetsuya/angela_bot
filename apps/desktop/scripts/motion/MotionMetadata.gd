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
	return hips_height.is_empty() or (layer == "base" and _valid_keys(hips_height, 2))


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

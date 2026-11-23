extends RefCounted
## Bind semantic animation data to one rig. The imported avatar is never modified on disk.

const Metadata = preload("res://scripts/motion/MotionMetadata.gd")
const Poses = preload("res://assets/animations/HumanoidPoses.gd")
const PACKAGED_MOTIONS := "res://assets/animations"
const RETARGETED_PACK := "quaternius.motion.json"
const MAX_FILE_BYTES := 8 * 1024 * 1024
const MAX_MOTIONS := 128
var entries := {}
var tracks_by_role := {}
var animations := AnimationLibrary.new()


func setup(model, rig_path: NodePath) -> void:
	var rig: Skeleton3D = model.skeleton
	for role in model.bones:
		tracks_by_role[role] = NodePath("%s:%s" % [rig_path, rig.get_bone_name(model.bones[role])])
	if FileAccess.file_exists(PACKAGED_MOTIONS.path_join(RETARGETED_PACK)):
		_load_file(PACKAGED_MOTIONS.path_join(RETARGETED_PACK), model)
	for id in Poses.SERIES:
		if entries.has(id):
			continue
		var series: Array = Poses.SERIES[id]
		var tracks := {}
		for role in series[1].keys() + series[2].keys():
			var first: Vector3 = series[1].get(role, Vector3.ZERO)
			var second: Vector3 = series[2].get(role, Vector3.ZERO)
			tracks[role] = [[0, first.x, first.y, first.z], [series[0] / 2, second.x, second.y, second.z],
				[series[0], first.x, first.y, first.z]]
		_install({"id":id, "layer":"base", "duration":series[0], "tracks":tracks}, model)
	_load_directory(PACKAGED_MOTIONS, model)
	var extra := OS.get_environment("ANGELA_MOTION_LIBRARY_DIR")
	if not extra.is_empty():
		_load_directory(extra, model)


func _load_directory(path: String, model) -> void:
	var dir := DirAccess.open(path)
	if not dir:
		push_warning("Motion library directory unavailable: " + path)
		return
	for filename in dir.get_files():
		if not filename.ends_with(".motion.json"):
			continue
		if path == PACKAGED_MOTIONS and filename == RETARGETED_PACK:
			continue
		_load_file(path.path_join(filename), model)


func _load_file(path: String, model) -> void:
	var file := FileAccess.open(path, FileAccess.READ)
	if not file or file.get_length() > MAX_FILE_BYTES:
		push_warning("Cannot read motion pack: " + path.get_file())
		return
	var pack: Variant = JSON.parse_string(file.get_as_text())
	if not pack is Dictionary or pack.get("version") != 1 or not pack.get("motions") is Array:
		push_warning("Invalid motion pack: " + path.get_file())
		return
	for data in pack.motions:
		if not data is Dictionary or not _install(data, model):
			push_warning("Skipped invalid or duplicate motion in " + path.get_file())


func _install(data: Dictionary, model) -> bool:
	var spec := Metadata.new()
	if not spec.read(data) or entries.has(spec.id) or entries.size() >= MAX_MOTIONS:
		return false
	var clip := Animation.new()
	clip.length = spec.duration
	clip.loop_mode = Animation.LOOP_LINEAR if spec.layer == "base" else Animation.LOOP_NONE
	var rig: Skeleton3D = model.skeleton
	for role in model.bones:
		if spec.layer != "base" and (role not in spec.mask or not spec.tracks.has(role)):
			continue
		var bone: int = model.bones[role]
		var track := clip.add_track(Animation.TYPE_ROTATION_3D)
		clip.track_set_path(track, tracks_by_role[role])
		var rest := rig.get_bone_rest(bone).basis.get_rotation_quaternion()
		var axes := rig.get_bone_global_rest(bone).basis.get_rotation_quaternion()
		var keys: Array = spec.tracks.get(role, [[0, 0, 0, 0]])
		for key in keys:
			var delta: Quaternion
			if spec.quaternion_keys and spec.tracks.has(role):
				delta = Quaternion(key[1], key[2], key[3], key[4]).normalized()
			else:
				delta = _relaxed_delta(role, Vector3(key[1], key[2], key[3]))
			clip.rotation_track_insert_key(track, key[0], (rest * axes.inverse() * delta * axes).normalized())
	if spec.layer == "base":
		_add_hip_height(clip, spec, model)
	elif clip.get_track_count() == 0:
		# This particular model has no joints for this optional gesture.
		return true
	entries[spec.id] = spec
	animations.add_animation(spec.id, clip)
	return true


static func _relaxed_delta(role: String, degrees: Vector3) -> Quaternion:
	# The hand-authored fallback poses measure arm angles from a relaxed VRM T-pose.
	if role == "leftUpperArm":
		degrees.z -= 68.0
	elif role == "rightUpperArm":
		degrees.z += 68.0
	return Quaternion.from_euler(degrees * PI / 180.0)


func _add_hip_height(clip: Animation, spec, model) -> void:
	var rig: Skeleton3D = model.skeleton
	var hips: int = model.bones.hips
	var head: int = model.bones.head
	var height := rig.get_bone_global_rest(hips).origin.distance_to(rig.get_bone_global_rest(head).origin)
	var up := Vector3.UP
	var parent := rig.get_bone_parent(hips)
	if parent >= 0:
		up = rig.get_bone_global_rest(parent).basis.inverse() * up
	var track := clip.add_track(Animation.TYPE_POSITION_3D)
	clip.track_set_path(track, tracks_by_role.hips)
	var keys: Array = spec.hips_height if not spec.hips_height.is_empty() else [[0.0, 0.0]]
	for key in keys:
		clip.position_track_insert_key(track, key[0], rig.get_bone_rest(hips).origin + up * (height * key[1]))

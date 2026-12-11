extends RefCounted
## Bind semantic animation data to one rig. The imported avatar is never modified on disk.

const Metadata = preload("res://scripts/motion/MotionMetadata.gd")
const Transition = preload("res://scripts/motion/PoseTransition.gd")
const Poses = preload("res://assets/animations/HumanoidPoses.gd")
const PACKAGED_MOTIONS := "res://assets/animations"
const RETARGETED_PACK := "quaternius.motion.json"
const MAX_FILE_BYTES := 8 * 1024 * 1024
const MAX_MOTIONS := 128
var _direction := {}
var entries := {}
var tracks_by_role := {}
var animations := AnimationLibrary.new()


func setup(model, rig_path: NodePath) -> void:
	var rig: Skeleton3D = model.skeleton
	var direction: Variant = JSON.parse_string(FileAccess.get_file_as_string(PACKAGED_MOTIONS.path_join("performance.json")))
	if direction is Dictionary:
		_direction = direction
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
	if _direction.has(data.get("id")):
		data = data.merged(_direction[data.id], false)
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
			if model.motion_reference.has(role):
				delta = delta * model.motion_reference[role]
			clip.rotation_track_insert_key(track, key[0], (rest * axes.inverse() * delta * axes).normalized())
	if spec.layer == "base":
		_add_hip_height(clip, spec, model)
		if spec.loop_seam > 0.0:
			_close_small_seams(clip, spec.loop_seam)
	elif clip.get_track_count() == 0:
		# This particular model has no joints for this optional gesture.
		return true
	_cache_pose_features(clip, spec)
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


func _cache_pose_features(clip: Animation, spec) -> void:
	var tracks := {}
	for role in spec.tracks:
		if tracks_by_role.has(role):
			tracks[role] = clip.find_track(tracks_by_role[role], Animation.TYPE_ROTATION_3D)
	# A few entry points in preparation preserve the authored stroke and contact timing.
	for fraction in [0.0, float(spec.phases[0]) * 0.5, float(spec.phases[0])]:
		spec.entry_features.append(_pose_sample(clip, spec.duration * fraction, tracks))
	spec.exit_features = _pose_sample(clip, spec.duration, tracks)


func _pose_sample(clip: Animation, time: float, tracks: Dictionary) -> Dictionary:
	var previous := maxf(0.0, time - 0.01)
	var next := minf(clip.length, time + 0.01)
	var rotations := {}
	var velocities := {}
	for role in tracks:
		var track: int = tracks[role]
		var a := clip.rotation_track_interpolate(track, previous)
		var b := clip.rotation_track_interpolate(track, next)
		rotations[role] = clip.rotation_track_interpolate(track, time)
		velocities[role] = Transition.rotation_vector(b * a.inverse()) / (next - previous)
	return {"time":time, "rotations":rotations, "velocities":velocities}

## Optional correction for a sampled cyclic take whose final frame differs
## slightly from its first. Ease just the tail onto the clip's entry trajectory.
func _close_small_seams(clip: Animation, window: float) -> void:
	for track in clip.get_track_count():
		var last := clip.track_get_key_count(track) - 1
		if last < 2 or clip.track_get_key_time(track, 0) > 0.00001 or absf(clip.track_get_key_time(track, last) - clip.length) > 0.0001:
			continue
		var first: Variant = clip.track_get_key_value(track, 0)
		var second: Variant = clip.track_get_key_value(track, 1)
		var end: Variant = clip.track_get_key_value(track, last)
		var dt := clip.track_get_key_time(track, 1)
		var speed: Vector3
		if first is Quaternion:
			var gap := Transition.rotation_vector(end * first.inverse()).length()
			if gap < 0.000001 or gap > deg_to_rad(2.5):
				continue
			speed = Transition.rotation_vector(second * first.inverse()) / dt
		else:
			var gap: float = end.distance_to(first)
			if gap < 0.000001 or gap > 0.0025:
				continue
			speed = (second - first) / dt
		for index in range(last, 0, -1):
			var ahead := clip.track_get_key_time(track, index) - clip.length
			if ahead < -window:
				break
			var weight := smoothstep(-window, 0.0, ahead)
			var current: Variant = clip.track_get_key_value(track, index)
			if first is Quaternion:
				var target: Quaternion = first
				if speed.length_squared() > 0.000001:
					target = Quaternion(speed.normalized(), speed.length() * ahead) * first
				clip.track_set_key_value(track, index, current.slerp(target, weight).normalized())
			else:
				clip.track_set_key_value(track, index, current.lerp(first + speed * ahead, weight))

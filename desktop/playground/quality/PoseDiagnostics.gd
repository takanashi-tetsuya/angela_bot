extends RefCounted
## Observer for Skeleton3D.skeleton_updated, after every production modifier.
## Thresholds flag frames for inspection; they are not anatomical measurements.
const ROLES := ["hips", "spine", "chest", "neck", "head", "leftEye", "rightEye",
	"leftShoulder", "rightShoulder", "leftUpperArm", "rightUpperArm", "leftLowerArm",
	"rightLowerArm", "leftHand", "rightHand", "leftUpperLeg", "rightUpperLeg",
	"leftLowerLeg", "rightLowerLeg", "leftFoot", "rightFoot"]
const LIMIT_DEG := {"neck":55.0,"head":70.0,"leftEye":34.0,"rightEye":34.0,
	"leftShoulder":70.0,"rightShoulder":70.0,"leftLowerArm":165.0,"rightLowerArm":165.0,
	"leftLowerLeg":165.0,"rightLowerLeg":165.0}
const STANCES := ["idle","think","work","speak","remind","confused","attentive","rest"]
const TRIGGERS := {"step_deg":16.0, "speed_deg_s":850.0, "accel_deg_s2":22000.0,
	"rom_excess_deg":0.5, "foot_drift_cm":1.5, "torso_overlap_cm":0.6, "writer_conflicts":0.5}

var avatar
var rig: Skeleton3D
var indices := {}
var rest := {}
var pose := {}
var positions := {}
var velocity := {}
var pose_vector := {}
var velocity_vector := {}
var lane_writers := {}
var exposure := {}
var hand_holds := {}
var now := {}
var peak := {}
var flagged_seconds := {}
var worst_bone := {}
var worst_time := {}
var samples := 0
var clock := 0.0
var last_role := ""
var fresh := false
var _captured := {}
var _last_rotation := {}
var _previous_velocity := {}
var _anchors := {}
var _torso_radius := 0.0
var _last_dt := 0.0


func bind(target) -> void:
	avatar = target
	rig = target.model.skeleton
	for role in ROLES:
		if target.model.bones.has(role):
			var idx: int = target.model.bones[role]
			indices[role] = idx
			rest[role] = rig.get_bone_rest(idx).basis.get_rotation_quaternion().normalized()
	if indices.has_all(["leftUpperArm", "rightUpperArm"]):
		var a := rig.to_global(rig.get_bone_global_rest(indices.leftUpperArm).origin)
		var b := rig.to_global(rig.get_bone_global_rest(indices.rightUpperArm).origin)
		_torso_radius = a.distance_to(b) * 0.29
	reset()


func reset() -> void:
	samples = 0
	fresh = false
	clock = 0.0
	_last_dt = 0.0
	_last_rotation.clear()
	_previous_velocity.clear()
	_anchors.clear()
	positions.clear()
	pose.clear()
	velocity.clear()
	pose_vector.clear()
	velocity_vector.clear()
	lane_writers.clear()
	exposure.clear()
	hand_holds.clear()
	for key in TRIGGERS:
		peak[key] = 0.0
		flagged_seconds[key] = 0.0
		worst_bone[key] = ""
		worst_time[key] = 0.0


## atan2 remains accurate for small angular steps at 144 FPS and treats q and -q alike.
static func rotation_vector(a: Quaternion, b: Quaternion) -> Vector3:
	var q := (a.inverse() * b).normalized()
	if q.w < 0:
		q = -q
	var xyz := Vector3(q.x,q.y,q.z)
	var length := xyz.length()
	return xyz * (2.0 if length < 0.000001 else 2.0 * atan2(length,q.w) / length)


## Several zero-time tree evaluations can emit skeleton_updated in a single tick.
## Keep the last submitted pose, then consume it once at the next frame boundary.
func capture() -> void:
	for role: String in indices:
		var idx: int = indices[role]
		_captured[role] = rig.get_bone_pose_rotation(idx).normalized()
		positions[role] = rig.to_global(rig.get_bone_global_pose(idx).origin)
	fresh = true


func sample(dt: float) -> void:
	if not fresh or dt <= 0.0 or not is_finite(dt):
		return
	fresh = false
	samples += 1
	clock += dt
	for key in TRIGGERS:
		now[key] = 0.0
	var labels := {}
	for role: String in indices:
		var q: Quaternion = _captured[role]
		var offset := rotation_vector(rest[role], q) * (180.0 / PI)
		pose_vector[role] = offset
		var angle := offset.length()
		pose[role] = angle
		if LIMIT_DEG.has(role):
			_record("rom_excess_deg", angle - float(LIMIT_DEG[role]), role, labels)
		if _last_rotation.has(role):
			var step := rotation_vector(_last_rotation[role], q) * (180.0 / PI)
			var speed := step / dt
			velocity[role] = speed.length()
			velocity_vector[role] = speed
			_record("step_deg", step.length(), role, labels)
			_record("speed_deg_s", speed.length(), role, labels)
			if _previous_velocity.has(role):
				var accel := speed.distance_to(_previous_velocity[role]) / ((dt + _last_dt) * 0.5)
				_record("accel_deg_s2", accel, role, labels)
			_previous_velocity[role] = speed
		_last_rotation[role] = q
	_measure_feet(labels)
	_measure_torso(labels)
	_measure_hand_hold()
	_measure_masks(labels,dt)
	for key in TRIGGERS:
		if now[key] > peak[key]:
			peak[key] = now[key]
			worst_bone[key] = labels.get(key,"")
			worst_time[key] = clock
		if now[key] > TRIGGERS[key]:
			flagged_seconds[key] += dt
	last_role = labels.get("speed_deg_s", "")
	_last_dt = dt


func _measure_feet(labels: Dictionary) -> void:
	# An independent stationary-stance reference works on the old rig without foot IK too.
	# Walking, sitting and unclassified external takes cannot claim stationary feet.
	if avatar.motion.action not in STANCES:
		_anchors.clear()
		return
	for role in ["leftFoot","rightFoot"]:
		if not positions.has(role):
			continue
		var pos: Vector3 = positions[role]
		if not _anchors.has(role):
			_anchors[role] = pos
		var anchor: Vector3 = _anchors[role]
		_record("foot_drift_cm", 100.0 * Vector2(pos.x-anchor.x, pos.z-anchor.z).length(), role, labels)


func _measure_torso(labels: Dictionary) -> void:
	# Wrist/elbow endpoints versus an inner torso capsule; cloth and fingers have no collider here.
	if _torso_radius <= 0 or not positions.has_all(["hips","chest"]):
		return
	var a: Vector3 = positions.hips
	var b: Vector3 = positions.chest
	if a.is_equal_approx(b):
		return
	for role in ["leftHand","rightHand","leftLowerArm","rightLowerArm"]:
		if positions.has(role):
			var point: Vector3 = positions[role]
			var line := Geometry3D.get_closest_point_to_segment(point, a, b)
			_record("torso_overlap_cm", 100.0 * (_torso_radius - point.distance_to(line)), role, labels)


## Signed lateral wrist separation in units of the posed shoulder span. Positive means
## each wrist is still on its own side relative to the other wrist, negative means crossed.
func _measure_hand_hold() -> void:
	var upper = avatar.motion.composer.lanes.upper
	if upper.playing.is_empty() or upper.weight() < 0.5:
		return
	if not positions.has_all(["leftUpperArm","rightUpperArm","leftHand","rightHand","hips","chest"]):
		return
	var spec = avatar.motion.catalog.entries[upper.playing]
	var tree: AnimationTree = avatar.get_node("World/Stage/Tree")
	var t := float(tree.get("parameters/upperClip/current_position"))
	if spec.has_method("phase_at"):
		if spec.phase_at(t) != "hold":
			return
	elif t / spec.duration < 0.35 or t / spec.duration > 0.65:
		return
	var across: Vector3 = positions.leftUpperArm - positions.rightUpperArm
	var up: Vector3 = positions.chest - positions.hips
	if across.length_squared() < 0.000001 or up.length_squared() < 0.000001:
		return
	var wrists: Vector3 = positions.leftHand - positions.rightHand
	var midpoint: Vector3 = (positions.leftHand + positions.rightHand) * 0.5 - positions.hips
	var gap := wrists.dot(across) / across.length_squared()
	var height := midpoint.dot(up) / up.length_squared()
	var entry: Dictionary = hand_holds.get(upper.playing,{"n":0,"mean_signed_gap_shoulders":0.0,"mean_height_torso":0.0})
	entry.n += 1
	entry.mean_signed_gap_shoulders += (gap - entry.mean_signed_gap_shoulders) / entry.n
	entry.mean_height_torso += (height - entry.mean_height_torso) / entry.n
	hand_holds[upper.playing] = entry


func _measure_masks(labels: Dictionary, dt: float) -> void:
	lane_writers.clear()
	var count := 0
	for layer: String in avatar.motion.composer.lanes:
		var lane = avatar.motion.composer.lanes[layer]
		var weight: float = lane.weight()
		if lane.playing.is_empty() or weight <= 0.01:
			continue
		if weight >= 0.1:
			if not exposure.has(lane.playing):
				exposure[lane.playing] = {"layer":layer,"first_s":clock,"last_s":clock,"seconds":0.0,"max_weight":0.0}
			var visible: Dictionary = exposure[lane.playing]
			visible.last_s = clock
			visible.seconds += dt
			visible.max_weight = maxf(visible.max_weight, weight)
		var graph: AnimationNodeBlendTree = avatar.get_node("World/Stage/Tree").tree_root
		var shot: AnimationNodeOneShot = graph.get_node(layer + "Shot")
		var clip: Animation = avatar.motion.get_animation(lane.playing)
		for role in indices:
			var path: NodePath = avatar.motion.catalog.tracks_by_role[role]
			if ((shot.filter_enabled and not shot.is_path_filtered(path))
					or clip.find_track(path, Animation.TYPE_ROTATION_3D) < 0):
				continue
			if lane_writers.has(role):
				count += 1
				_record("writer_conflicts", count, "%s: %s/%s" % [role,lane_writers[role],layer], labels)
			lane_writers[role] = layer


func _record(key: String, value: float, role: String, labels: Dictionary) -> void:
	if value > now[key]:
		now[key] = value
		labels[key] = role


func report() -> Dictionary:
	return {"samples":samples, "simulated_s":clock, "peak":peak.duplicate(),
		"worst_bone":worst_bone.duplicate(), "worst_time_s":worst_time.duplicate(), "flagged_seconds":flagged_seconds.duplicate(),
		"gesture_exposure":exposure.duplicate(true), "hand_holds":hand_holds.duplicate(true), "thresholds":TRIGGERS, "torso_radius_m":_torso_radius, "observed_bones":indices.keys()}

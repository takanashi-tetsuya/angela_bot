extends RefCounted
## Project the retargeted walk's stride onto the desktop and spend only confirmed movement.

const TURN_ANGLE := 62.0
const TURN_RATE := 155.0
var active := false
var target_yaw := 0.0
var yaw := 0.0
var phase := 0.0
var target_phase := 0.0
var speed := 0.0
var distance := 0.0
var _seconds := 0.0


func begin() -> void:
	active = true
	phase = 0.0
	target_phase = 0.0
	distance = 0.0
	_seconds = 0.0
	speed = 0.0


func end() -> void:
	active = false
	target_yaw = 0.0


func confirm(displacement: Vector2, elapsed: float, stride_px: float, clip_seconds: float) -> void:
	if not active or elapsed <= _seconds or stride_px <= 0.0:
		return
	var offset := displacement.length()
	var segment_speed := (offset - distance) / (elapsed - _seconds)
	distance = offset
	_seconds = elapsed
	var heading := rad_to_deg(atan2(displacement.x, displacement.y))
	target_yaw = clampf(heading, -TURN_ANGLE, TURN_ANGLE) if absf(displacement.y) < 0.0001 else heading
	target_phase = absf(offset) * clip_seconds / stride_px
	speed = clampf(segment_speed * clip_seconds / stride_px, 0.0, 3.0)


func advance_yaw(delta: float, skill_yaw: float) -> float:
	var desired := target_yaw if active else skill_yaw
	yaw = rad_to_deg(rotate_toward(deg_to_rad(yaw), deg_to_rad(desired), deg_to_rad(TURN_RATE) * minf(delta, 0.15)))
	return deg_to_rad(yaw)


func base_speed(delta: float) -> float:
	if not active or delta <= 0:
		return 0.0
	var seconds := minf(maxf(0.0, target_phase - phase), speed * delta)
	phase += seconds
	return seconds / delta


## Sample both feet in the already-retargeted locomotion clip. A complete gait
## cycle contains two steps. Rigs without feet use a shin-length ankle estimate.
static func measure_stride(model, controller) -> float:
	var clip := controller.get_animation("walk") as Animation
	if not clip:
		return 0.0
	var rig: Skeleton3D = model.skeleton
	var tracks := {}
	for index in clip.get_track_count():
		if clip.track_get_type(index) == Animation.TYPE_ROTATION_3D:
			var path := clip.track_get_path(index)
			tracks[rig.find_bone(path.get_concatenated_subnames())] = index
	var legs := []
	for side in ["left", "right"]:
		if not model.bones.has(side + "LowerLeg") or not model.bones.has(side + "UpperLeg"):
			return 0.0
		var has_foot: bool = model.bones.has(side + "Foot")
		var endpoint: int = model.bones[side + ("Foot" if has_foot else "LowerLeg")]
		var tip := Vector3.ZERO
		if not has_foot:
			var knee := rig.get_bone_global_rest(endpoint)
			var upper := rig.get_bone_global_rest(model.bones[side + "UpperLeg"])
			tip = knee.basis.inverse() * (knee.origin - upper.origin)
		var chain := []
		var index := endpoint
		while index >= 0:
			chain.push_front([rig.get_bone_rest(index), tracks.get(index, -1)])
			index = rig.get_bone_parent(index)
		legs.append({"chain": chain, "tip": tip})
	var min_gap := INF
	var max_gap := -INF
	for sample in 25:
		var t := clip.length * sample / 24.0
		var feet: Array[Vector3] = []
		for leg: Dictionary in legs:
			var pose := Transform3D.IDENTITY
			for bone: Array in leg.chain:
				var joint: Transform3D = bone[0]
				if bone[1] >= 0:
					joint.basis = Basis(clip.rotation_track_interpolate(bone[1], t))
				pose *= joint
			feet.append(rig.global_transform * (pose * leg.tip))
		var gap := feet[0].z - feet[1].z
		min_gap = minf(min_gap, gap)
		max_gap = maxf(max_gap, gap)
	return max_gap - min_gap

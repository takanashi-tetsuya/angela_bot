extends RefCounted
## Analytic two-link IK in Skeleton3D coordinates. Runs once after pose coordination.
## Only declared planted effectors acquire anchors. All coordinates are metres on our Y-up rigs.

const EPSILON := 0.00001
const FEET := ["leftFoot", "rightFoot"]
const HANDS := ["leftHand", "rightHand"]
var chains := {}
var contacts := {}
var diagnostics := {}
var _anchors := {}
var _lifted := {}
var _last_foot := {}
var _settle_time := {}
var _pelvis_drop := 0.0
var _arm_target := Vector3.INF

func setup(model) -> void:
	for role in FEET + HANDS:
		var leg: bool = role in FEET
		var side: String = role.trim_suffix("Foot" if leg else "Hand")
		var upper: String = side + ("UpperLeg" if leg else "UpperArm")
		var lower: String = side + ("LowerLeg" if leg else "LowerArm")
		if not model.bones.has_all([upper, lower, role]):
			continue
		var rig: Skeleton3D = model.skeleton
		var a: int = model.bones[upper]
		var b: int = model.bones[lower]
		var c: int = model.bones[role]
		if not _descends_from(rig, b, a) or not _descends_from(rig, c, b):
			continue
		var first := rig.get_bone_global_rest(a).origin.distance_to(rig.get_bone_global_rest(b).origin)
		var last := rig.get_bone_global_rest(b).origin.distance_to(rig.get_bone_global_rest(c).origin)
		if minf(first, last) > EPSILON:
			chains[role] = {"upper":a, "middle":b, "end":c, "length":first + last}

func _descends_from(rig: Skeleton3D, bone: int, ancestor: int) -> bool:
	var parent := rig.get_bone_parent(bone)
	while parent >= 0 and parent != ancestor:
		parent = rig.get_bone_parent(parent)
	return parent == ancestor

func clear() -> void:
	_anchors.clear()
	_lifted.clear()
	_last_foot.clear()
	_settle_time.clear()
	contacts.clear()
	diagnostics.clear()
	_arm_target = Vector3.INF
	_pelvis_drop = 0.0

func solve(model, requested: Array, reach_target: Vector3, arm_weight: float, dt: float) -> void:
	var rig: Skeleton3D = model.skeleton
	contacts.clear()
	var needed_drop := 0.0
	for role: String in chains:
		var chain: Dictionary = chains[role]
		var planted := role in requested
		var leg := role in FEET
		var raw_pose := rig.get_bone_global_pose(chain.end)
		if leg:
			var previous: Vector3 = _last_foot.get(role, raw_pose.origin)
			if dt > 0.00001:
				var speed := raw_pose.origin.distance_to(previous) / dt
				_last_foot[role] = raw_pose.origin
				if planted and speed < float(chain.length) * 0.30:
					_settle_time[role] = _settle_time.get(role, 0.0) + dt
				else:
					_settle_time[role] = 0.0
			if not planted:
				_lifted[role] = true
		if not _anchors.has(role):
			if not planted or (leg and _lifted.has(role) and _settle_time.get(role, 0.0) < 0.08):
				continue
			if leg:
				raw_pose = _ground_anchor(rig, chain.end, raw_pose)
				_lifted.erase(role)
			_anchors[role] = {"pose":raw_pose, "weight":0.0}
		var entry: Dictionary = _anchors[role]
		entry.weight = move_toward(entry.weight, 1.0 if planted else 0.0, dt * 7.5)
		if not planted and entry.weight <= 0.0:
			_anchors.erase(role)
			continue
		if role in FEET and planted:
			var root := rig.get_bone_global_pose(chain.upper).origin
			var separation: Vector3 = root - entry.pose.origin
			# Retain a small bend before reaching the knee singularity. A lagging
			# pelvis here can turn millimetres of hip travel into a sharp knee snap.
			var radius := float(chain.length) * 0.989
			var horizontal_sq := separation.x * separation.x + separation.z * separation.z
			var height := sqrt(maxf(radius * radius - horizontal_sq, 0.0))
			var excess := clampf(separation.y - height, 0.0, chain.length * 0.09)
			needed_drop = maxf(needed_drop, excess * entry.weight)
	if needed_drop > _pelvis_drop:
		_pelvis_drop = move_toward(_pelvis_drop, needed_drop, dt * 0.75)
	else:
		_pelvis_drop = lerpf(_pelvis_drop, needed_drop, 1.0 - exp(-9.0 * dt))
	if _pelvis_drop > EPSILON:
		var hip: int = model.bones.hips
		var parent := rig.get_bone_parent(hip)
		var down := Vector3.DOWN * _pelvis_drop
		if parent >= 0:
			down = rig.get_bone_global_pose(parent).basis.inverse() * down
		rig.set_bone_pose_position(hip, rig.get_bone_pose_position(hip) + down)

	diagnostics = {"available":chains.keys(), "arm_weight":0.0, "pelvis_drop_m":_pelvis_drop, "bends_deg":{}}
	for role: String in _anchors:
		var chain: Dictionary = chains[role]
		var entry: Dictionary = _anchors[role]
		var leg: bool = role in FEET
		var pole := Vector3.BACK if leg else Vector3(-0.50 if role == "rightHand" else 0.50, -1.0, -0.25)
		var bend := _solve_chain(rig, chain, entry.pose.origin, pole, entry.weight, leg)
		var now := rig.get_bone_global_pose(chain.end)
		# Keep the foot's captured orientation as the knee bends and the pelvis rotates.
		var desired: Quaternion = entry.pose.basis.get_rotation_quaternion()
		_set_global_rotation(rig, chain.end, now.basis.get_rotation_quaternion().slerp(desired, entry.weight))
		contacts[role] = {"anchor":entry.pose.origin, "slip_m":now.origin.distance_to(entry.pose.origin),
				"weight":entry.weight, "releasing":role not in requested}
		diagnostics.bends_deg[role] = bend
	# An explicitly planted hand owns its chain until the contact fades.
	if (arm_weight > 0.0001 and reach_target.is_finite() and chains.has("rightHand")
			and not _anchors.has("rightHand")):
		var chain: Dictionary = chains.rightHand
		if not _arm_target.is_finite():
			_arm_target = rig.get_bone_global_pose(chain.end).origin
		_arm_target = _arm_target.lerp(reach_target, 1.0 - exp(-17.0 * dt))
		var pole := Vector3(-0.60, -1.0, -0.20)
		diagnostics.bends_deg.rightHand = _solve_chain(rig, chain, _arm_target, pole, arm_weight, false)
		diagnostics.arm_target = _arm_target
		diagnostics.arm_weight = arm_weight
		diagnostics.arm_error_m = rig.get_bone_global_pose(chain.end).origin.distance_to(_arm_target)
		diagnostics.arm_range_m = chain.length
		diagnostics.outside_arm_range = rig.get_bone_global_pose(chain.upper).origin.distance_to(_arm_target) > chain.length
	else:
		_arm_target = Vector3.INF

func _ground_anchor(rig: Skeleton3D, index: int, pose: Transform3D) -> Transform3D:
	# The neutral ankle height is our sole offset for a flat support plane. Preserve
	# the performed heading as well as the character's authored shoe/foot rest pitch.
	var rest := rig.get_bone_global_rest(index)
	var facing := (pose.basis * rest.basis.inverse()) * Vector3.BACK
	var heading := atan2(facing.x, facing.z)
	pose.basis = Basis(Vector3.UP, heading) * rest.basis
	pose.origin.y = rest.origin.y
	return pose

func _solve_chain(rig: Skeleton3D, chain: Dictionary, target: Vector3, pole: Vector3, weight: float, leg: bool) -> float:
	var a := rig.get_bone_global_pose(chain.upper).origin
	var b := rig.get_bone_global_pose(chain.middle).origin
	var c := rig.get_bone_global_pose(chain.end).origin
	var first := a.distance_to(b)
	var last := b.distance_to(c)
	if minf(first, last) < EPSILON or a.distance_squared_to(target) < EPSILON * EPSILON:
		return 0.0
	var line := (target - a).normalized()
	# Limit flexion in endpoint space. This also keeps straight limbs away from singularity.
	var min_bend := deg_to_rad(7.0)
	var max_bend := deg_to_rad(145.0 if leg else 140.0)
	var near := sqrt(first * first + last * last + 2.0 * first * last * cos(max_bend))
	var far := sqrt(first * first + last * last + 2.0 * first * last * cos(min_bend))
	var distance := clampf(a.distance_to(target), near, far)
	var along := (first * first - last * last + distance * distance) / (2.0 * distance)
	var height := sqrt(maxf(first * first - along * along, 0.0))
	var perpendicular := pole.slide(line)
	if perpendicular.length_squared() < 0.002:
		perpendicular = (b - a).slide(line)
	if perpendicular.length_squared() < EPSILON:
		perpendicular = line.cross(Vector3.RIGHT if absf(line.x) < 0.8 else Vector3.UP)
	var elbow := a + line * along + perpendicular.normalized() * height
	var corrected_tip := a + line * distance
	# Blend both solved local rotations against the original clip. Weighting an endpoint
	# alone can change the elbow plane discontinuously when a nearly straight arm starts.
	var initial_upper := rig.get_bone_pose_rotation(chain.upper)
	var initial_middle := rig.get_bone_pose_rotation(chain.middle)
	_swing(rig, chain.upper, b - a, elbow - a, 65.0 if leg else 105.0)
	b = rig.get_bone_global_pose(chain.middle).origin
	c = rig.get_bone_global_pose(chain.end).origin
	_swing(rig, chain.middle, c - b, corrected_tip - b, 95.0 if leg else 135.0)
	rig.set_bone_pose_rotation(chain.upper, initial_upper.slerp(rig.get_bone_pose_rotation(chain.upper), weight))
	rig.set_bone_pose_rotation(chain.middle, initial_middle.slerp(rig.get_bone_pose_rotation(chain.middle), weight))
	a = rig.get_bone_global_pose(chain.upper).origin
	b = rig.get_bone_global_pose(chain.middle).origin
	c = rig.get_bone_global_pose(chain.end).origin
	return rad_to_deg((b - a).angle_to(c - b))

func _swing(rig: Skeleton3D, index: int, start: Vector3, end: Vector3, cone_deg: float) -> void:
	if minf(start.length_squared(), end.length_squared()) < EPSILON * EPSILON:
		return
	var rotation := Quaternion(start.normalized(), end.normalized())
	var angle := rotation.get_angle()
	if angle > deg_to_rad(cone_deg):
		rotation = Quaternion.IDENTITY.slerp(rotation, deg_to_rad(cone_deg) / angle)
	_set_global_rotation(rig, index, rotation * rig.get_bone_global_pose(index).basis.get_rotation_quaternion())

func _set_global_rotation(rig: Skeleton3D, index: int, orientation: Quaternion) -> void:
	var parent := rig.get_bone_parent(index)
	if parent >= 0:
		orientation = rig.get_bone_global_pose(parent).basis.get_rotation_quaternion().inverse() * orientation
	rig.set_bone_pose_rotation(index, orientation.normalized())

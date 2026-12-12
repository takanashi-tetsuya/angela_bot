extends SkeletonModifier3D
## Apply procedural offsets to this frame's composed pose before hair simulation.

const ProceduralMotion = preload("res://scripts/ProceduralMotion.gd")
const SecondaryMotion = preload("res://scripts/SecondaryMotion.gd")

const Coordinator = preload("res://scripts/motion/FullBodyCoordinator.gd")
const ContactIK = preload("res://scripts/motion/ContactIK.gd")
const PointingHand = preload("res://scripts/motion/PointingHand.gd")

var model
var coordinator := Coordinator.new()
var constraints := ContactIK.new()
var pointing_hand := PointingHand.new()
var features := {"coordinator":true, "ik":true, "micro":true, "secondary":true}
var _performance
var _reach_target := Vector3.INF
var _upper_mask: Array = []
var _finger_groups := {}
var _hand_relax := {}
var _lag := Vector2.ZERO
var _cloth_lag := Vector2.ZERO
var _last_hips := Vector3.ZERO
var _last_head := Quaternion.IDENTITY
var _has_last_head := false
var dynamics := ProceduralMotion.new()
var gaze: Vector2:
	get: return dynamics.gaze
var clock := 0.0
var target_gaze := Vector2.ZERO
var head_layer_weight := 0.0
var action := "idle"
var suit_lights
var _stride := 0.0
var _panel := 0.0
var _rest_axes := {}
var _springs: SpringBoneSimulator3D
var _fallback_hair: Array[int] = []


func set_performance(controller) -> void:
	_performance = controller

func set_feature(feature: String, enabled: bool) -> void:
	if not features.has(feature):
		return
	features[feature] = enabled
	if feature == "ik" and not enabled:
		constraints.clear()
		pointing_hand.reset()
	if feature == "secondary":
		_has_last_head = false
		if _springs:
			_springs.active = active and enabled
			if _springs.active:
				_springs.reset()

func set_reach_target(point: Vector3) -> void:
	if point.is_finite() or point == Vector3.INF:
		_reach_target = point

func reset_seed(value: int) -> void:
	dynamics.reset_seed(value)
	clock = 0.0
	coordinator = Coordinator.new()
	pointing_hand.reset()
	_hand_relax.clear()
	constraints.clear()
	_lag = Vector2.ZERO
	_cloth_lag = Vector2.ZERO
	_has_last_head = false
	if _springs:
		_springs.reset()

func role_is_occupied(role: String) -> bool:
	return role in _upper_mask

func _ready() -> void:
	constraints.setup(model)
	pointing_hand.setup(model)
	# Cache only finger roles explicitly mapped by the avatar. The thumb's asymmetric
	# opposition axis needs a hand-specific pose and is left to authored performance.
	var fingers: Variant = model.get("finger_bones")
	if fingers is Dictionary:
		for role: String in fingers:
			if role.contains("Thumb") or not role.ends_with("Proximal"):
				continue
			var side := "left" if role.begins_with("left") else "right"
			if not _finger_groups.has(side):
				_finger_groups[side] = []
			_finger_groups[side].append(fingers[role])
	# Skeleton modifiers execute in sibling order. Add the simulator after this modifier.
	call_deferred("_install_springs")


func _install_springs() -> void:
	if model == null or not is_inside_tree():
		return
	_springs = SecondaryMotion.install(model)
	_fallback_hair.assign(model.hair.filter(func(i): return not model.spring_bones.has(i)))
	if _springs:
		_springs.active = active and features.secondary


func set_motion_active(enabled: bool) -> void:
	active = enabled
	if not enabled:
		constraints.clear()
		_has_last_head = false
	if _springs:
		_springs.active = enabled and features.secondary
		if enabled:
			_springs.reset()


func set_context(activity: String, emotion: String, intensity: float) -> void:
	dynamics.set_context(activity, emotion, intensity)


func set_gaze_attention(mode: String, target := Vector2.ZERO) -> void:
	dynamics.set_attention(mode, target)


func debug_state() -> Dictionary:
	return {"attention":dynamics.attention, "head_deg":dynamics.head_degrees,
			"eyes_deg":dynamics.eye_degrees, "breath":dynamics.breath, "balance":dynamics.balance,
			"spring_chains":_springs.setting_count if _springs else 0, "features":features.duplicate(),
			"contacts":constraints.contacts.duplicate(true), "ik":constraints.diagnostics.duplicate(true),
			"coordination":{"weight":coordinator.weight if features.coordinator else 0.0,
					"turn_deg":coordinator.turn if features.coordinator else Vector2.ZERO}}

func _process_modification_with_delta(delta: float) -> void:
	if model == null:
		return
	# Godot evaluates this with the post-mixer pose and restores the upstream pose
	# afterwards. All stateful body passes advance on this same skeleton clock.
	var dt := clampf(delta, 0.0, 0.25)
	clock += dt
	var upper_weight := 0.0
	var reach := 0.0
	var point := 0.0
	var requested: Array = []
	_upper_mask = []
	if _performance:
		action = _performance.action
		head_layer_weight = _performance.layer_weight("head")
		var upper = _performance.composer.lanes.upper
		upper_weight = upper.weight()
		if not upper.playing.is_empty():
			var spec = _performance.catalog.entries[upper.playing]
			_upper_mask = spec.mask
			if "point" in spec.semantics or "reach" in spec.semantics:
				var phase := clampf(upper.position() / spec.duration, 0.0, 1.0)
				reach = upper_weight * smoothstep(0.0, spec.phases[0], phase)
				reach *= 1.0 - smoothstep(spec.phases[2], 1.0, phase)
				if "point" in spec.semantics and "rightHand" not in _upper_mask:
					point = reach
		requested = _performance.contacts() if features.ik else []
	var gaze_override := Vector2.INF
	if _reach_target.is_finite() and reach > 0.0:
		var eye: Vector3 = model.skeleton.get_bone_global_pose(model.bones.head).origin
		var ray := (_reach_target - eye).normalized()
		gaze_override = Vector2(ray.x, -ray.y)
	dynamics.advance(dt, target_gaze, action, head_layer_weight, upper_weight, features.micro, gaze_override)
	var blend := 1.0 - exp(-dt * 4.0)
	_stride = lerpf(_stride, 1.0 if action in ["walk", "formal_walk"] else 0.0, blend)
	_panel = lerpf(_panel, 1.0 if action in ["work", "remind"] else 0.0, blend)
	if suit_lights:
		suit_lights.update(clock, _panel)
	var breath: float = dynamics.breath if features.micro else 0.0
	var balance: float = dynamics.balance if features.micro else 0.0
	_tilt("chest", Vector3(breath * 1.15, 0, 0))
	_tilt("hips", Vector3(0, balance * 1.1, balance * 1.6))
	_tilt("spine", Vector3(0, -balance * 0.7, -balance))
	_tilt("leftShoulder", Vector3(breath * 0.45, 0, -balance * 0.5))
	_tilt("rightShoulder", Vector3(breath * 0.45, 0, balance * 0.5))
	coordinator.update(model, reach, _reach_target, dynamics.gaze, dynamics.emotion, dynamics.intensity, dt)
	if _performance and features.coordinator:
		coordinator.apply(self)
	var angles := dynamics.head_degrees
	if features.micro and _performance:
		angles += dynamics.head_drift * (1.0 - head_layer_weight)
	if _performance and features.coordinator and model.bones.has("neck"):
		_tilt("neck", Vector3(angles.y, angles.x, 0) * 0.30)
		angles *= 0.70
	_tilt("head", Vector3(angles.y, angles.x, 0))
	for eye in ["leftEye", "rightEye"]:
		_tilt(eye, Vector3(dynamics.eye_degrees.y, dynamics.eye_degrees.x, 0))
	if _performance and features.micro:
		_relax_hands(dt)
	if _performance and features.ik:
		constraints.solve(model, requested, coordinator.target, coordinator.arm_weight, dt)
		if not constraints.contacts.has("rightHand"):
			pointing_hand.apply(model, point, coordinator.target, dt)
			if pointing_hand.weight > 0.01:
				constraints.diagnostics["index_error_deg"] = pointing_hand.ray_error_deg
		else:
			pointing_hand.reset()
	if features.secondary:
		_update_accessories(dt, breath, balance)
	for index: int in model.equipment_hinges:
		_rotate(index, Vector3(0, -22.0 * _panel, 4.0 * _panel))

func _relax_hands(dt: float) -> void:
	for side: String in _finger_groups:
		var hand := side + "Hand"
		var goal := 0.0 if role_is_occupied(hand) or hand in constraints.contacts else dynamics.relax
		# A new OneShot can set its lane weight to one immediately. Let the small
		# wrist/finger release finish smoothly as that performance acquires the hand.
		var quiet := lerpf(_hand_relax.get(side, 0.0), goal, 1.0 - exp(-dt * 12.0))
		_hand_relax[side] = quiet
		var sign_side := -1.0 if side == "left" else 1.0
		_tilt(hand, Vector3(0, quiet * sign_side * 0.7, quiet * sign_side * 1.0))
		for index: int in _finger_groups[side]:
			_rotate(index, Vector3(0, 0, quiet * sign_side * 2.6))

func _update_accessories(dt: float, breath: float, balance: float) -> void:
	var head: Quaternion = model.skeleton.get_bone_global_pose(model.bones.head).basis.get_rotation_quaternion()
	var hips: Vector3 = model.skeleton.get_bone_global_pose(model.bones.hips).origin
	var drive := Vector2.ZERO
	var cloth_drive := Vector2.ZERO
	if _has_last_head and dt > 0.0001:
		var diff := head * _last_head.inverse()
		if diff.w < 0.0:
			diff = -diff
		var velocity := Vector3(diff.x, diff.y, diff.z) * (2.0 / dt)
		drive = Vector2(-velocity.x, -velocity.y).limit_length(2.5)
		var hip_velocity := (hips - _last_hips) / dt
		cloth_drive = (Vector2(-hip_velocity.z, hip_velocity.x) * 9.0).limit_length(3.5)
	if dt > 0.0:
		_last_head = head
		_last_hips = hips
		_has_last_head = true
		_lag = _lag.lerp(drive, 1.0 - exp(-dt * 5.0))
		_cloth_lag = _cloth_lag.lerp(cloth_drive, 1.0 - exp(-dt * 4.0))
	# Native springs exclusively own authored chains. Unchained accessories respond
	# to filtered head velocity, breath and gait with bounded additive deformation.
	for i in _fallback_hair.size():
		_rotate(_fallback_hair[i], Vector3(_lag.x, 0, _lag.y + sin(clock * 1.9 + i * 0.32) * 0.8 + gaze.x))
	for index: int in model.garment_bones:
		if not model.spring_bones.has(index) and index not in _fallback_hair:
			var lift := 1.6 * breath + 5 * _stride + _cloth_lag.x
			var sway := 2 * balance + 4 * _stride * sin(clock * TAU / 0.95) + _cloth_lag.y
			_rotate(index, Vector3(lift, 0, sway))

func _tilt(role: String, degrees: Vector3) -> void:
	if model.bones.has(role):
		_rotate(model.bones[role], degrees)


func _rotate(index: int, degrees: Vector3) -> void:
	var rig: Skeleton3D = model.skeleton
	if not _rest_axes.has(index):
		_rest_axes[index] = rig.get_bone_global_rest(index).basis.get_rotation_quaternion()
	var axes: Quaternion = _rest_axes[index]
	var offset := Quaternion.from_euler(degrees * PI / 180.0)
	rig.set_bone_pose_rotation(index, (rig.get_bone_pose_rotation(index) * axes.inverse() * offset * axes).normalized())

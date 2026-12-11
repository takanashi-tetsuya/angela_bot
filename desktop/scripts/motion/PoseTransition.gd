extends RefCounted
## Last composed pose (before IK), and independent finite-time corrections per joint.
## Rotation differences are shortest-arc vectors expressed in the bone parent's frame.

const MAX_ANGULAR_SPEED := 8.0
const MAX_ANGULAR_ACCEL := 55.0
const MAX_LINEAR_SPEED := 2.5
const MAX_LINEAR_ACCEL := 16.0

var enabled := true
var source := ""
var angular_speed_deg := 0.0
var linear_speed := 0.0
var _rig: Skeleton3D
var _bones := {}
var _hips: int
var _rotation := {}
var _velocity := {}
var _acceleration := {}
var _position := Vector3.ZERO
var _linear_velocity := Vector3.ZERO
var _linear_accel := Vector3.ZERO
var _rotation_offsets := {}
var _position_offset := {}
var _duration := 0.0
var _remaining := 0.0
var last_settle_time := 0.0


func setup(model, roles: Array) -> void:
	_rig = model.skeleton
	_hips = model.bones.hips
	for role in roles:
		if model.bones.has(role):
			_bones[role] = model.bones[role]
	reset()


func reset() -> void:
	_rotation_offsets.clear()
	_position_offset.clear()
	_remaining = 0.0
	for role in _bones:
		_rotation[role] = _rig.get_bone_pose_rotation(_bones[role])
		_velocity[role] = Vector3.ZERO
		_acceleration[role] = Vector3.ZERO
	_position = _rig.get_bone_pose_position(_hips)
	_linear_velocity = Vector3.ZERO
	_linear_accel = Vector3.ZERO


func angular_velocity(role: String) -> Vector3:
	return _velocity.get(role, Vector3.ZERO)


func local_rotation(role: String) -> Quaternion:
	return _rotation.get(role, Quaternion.IDENTITY)


static func rotation_vector(q: Quaternion) -> Vector3:
	var unit := q.normalized()
	if unit.w < 0.0:
		unit = -unit
	var imaginary := Vector3(unit.x, unit.y, unit.z)
	var sine := imaginary.length()
	return imaginary * (2.0 * atan2(sine, unit.w) / sine) if sine > 0.000001 else imaginary * 2.0


## Called after sampling the incoming graph at its starting time. Preserve the
## outgoing visible pose even if several independent requests arrive in one tick.
func begin(roles: Array, seconds: float, from: String, include_hips: bool) -> void:
	last_settle_time = seconds
	if not enabled or seconds <= 0.0001:
		return
	_duration = maxf(_remaining, seconds)
	source = from
	_remaining = maxf(_remaining, seconds)
	for role in roles:
		if not _bones.has(role):
			continue
		var bone: int = _bones[role]
		var target := _rig.get_bone_pose_rotation(bone)
		var displacement := rotation_vector(_rotation[role] * target.inverse())
		var settle := _settle_time(displacement.length(), seconds, MAX_ANGULAR_SPEED, MAX_ANGULAR_ACCEL)
		_rotation_offsets[role] = _offset(displacement, _velocity[role], _acceleration[role], settle, target)
		_remaining = maxf(_remaining, settle)
		_duration = maxf(_duration, settle)
		last_settle_time = maxf(last_settle_time, settle)
	if include_hips:
		var target := _rig.get_bone_pose_position(_hips)
		var settle := _settle_time(_position.distance_to(target), seconds, MAX_LINEAR_SPEED, MAX_LINEAR_ACCEL)
		_position_offset = _offset(_position - target, _linear_velocity, _linear_accel, settle, target)
		_remaining = maxf(_remaining, settle)
		_duration = maxf(_duration, settle)
		last_settle_time = maxf(last_settle_time, settle)
	# A zero-time mixer evaluation overwrote every tracked bone, including earlier
	# corrections on other lanes. Restore the last composed output for all of them.
	for role in _rotation_offsets:
		_rig.set_bone_pose_rotation(_bones[role], _rotation[role])
	if not _position_offset.is_empty():
		_rig.set_bone_pose_position(_hips, _position)


## The peak first and second derivatives of unit quintic smoothstep are
## 1.875 and ~5.774. Large angular gaps need more time than a small hand change.
func _settle_time(distance: float, authored: float, speed_limit: float, accel_limit: float) -> float:
	return maxf(authored, maxf(1.875 * distance / speed_limit, sqrt(5.774 * distance / accel_limit)))


func _offset(distance: Vector3, speed: Vector3, acceleration: Vector3, duration: float, target: Variant) -> Dictionary:
	return {"x":distance, "v":speed, "a":acceleration, "target":target, "duration":duration, "age":0.0}


## Quintic Hermite offset with x,v,a=0 at the far endpoint. At entry, subtract
## the incoming target's measured velocity, then bound tangents to avoid overshoot.
func _decay(offset: Dictionary, dt: float, incoming: Vector3, max_speed: float, max_accel: float) -> Vector3:
	var length: float = offset.duration
	if offset.age == 0.0:
		var tangent: Vector3 = offset.v - incoming
		if offset.target is Quaternion:
			# For q_out = exp(x) * q_target, transport target angular velocity
			# through exp(x), then apply the inverse SO(3) left Jacobian.
			var axis_angle: Vector3 = offset.x
			var theta := axis_angle.length()
			if theta > 0.0001:
				var rotation := Quaternion(axis_angle / theta, theta)
				var spin: Vector3 = offset.v - rotation * incoming
				var cross := axis_angle.cross(spin)
				var coefficient := (1.0 - 0.5 * theta / tan(0.5 * theta)) / (theta * theta)
				tangent = spin - 0.5 * cross + coefficient * axis_angle.cross(cross)
		offset.v = tangent.limit_length(max_speed)
		offset.a = offset.a.limit_length(minf(max_accel, 1.0 + 6.0 * offset.x.length() / (length * length)))
	offset.age = minf(offset.age + dt, length)
	return _displacement_at(offset)


func _displacement_at(offset: Dictionary) -> Vector3:
	var length: float = offset.duration
	var u: float = offset.age / length
	var u2 := u * u
	var inv3 := pow(1.0 - u, 3.0)
	return inv3 * ((1.0 + 3.0*u + 6.0*u2) * offset.x + (u + 3.0*u2) * length * offset.v
			+ 0.5 * u2 * length * length * offset.a)


## An inspector slider can ask Godot to evaluate at the same time with a new
## layer weight. Keep active residuals without consuming history or a time step.
func apply_at_current_time() -> void:
	for role in _bones:
		var bone: int = _bones[role]
		var target := _rig.get_bone_pose_rotation(bone)
		if _rotation_offsets.has(role):
			var correction := _displacement_at(_rotation_offsets[role])
			var angle := correction.length()
			if angle > 0.000001:
				target = (Quaternion(correction / angle, angle) * target).normalized()
				_rig.set_bone_pose_rotation(bone, target)
		_rotation[role] = target
	_position = _rig.get_bone_pose_position(_hips)
	if not _position_offset.is_empty():
		_position += _displacement_at(_position_offset)
		_rig.set_bone_pose_position(_hips, _position)


func advance(dt: float) -> void:
	if dt <= 0.0:
		return
	angular_speed_deg = 0.0
	_remaining = maxf(_remaining - dt, 0.0)
	for role in _bones:
		var bone: int = _bones[role]
		var target := _rig.get_bone_pose_rotation(bone)
		if _rotation_offsets.has(role):
			var offset: Dictionary = _rotation_offsets[role]
			var incoming := Vector3.ZERO
			if offset.age == 0.0:
				incoming = rotation_vector(target * offset.target.inverse()) / dt
			var correction := _decay(offset, dt, incoming, MAX_ANGULAR_SPEED, MAX_ANGULAR_ACCEL)
			var angle := correction.length()
			if angle > 0.000001:
				target = (Quaternion(correction / angle, angle) * target).normalized()
				_rig.set_bone_pose_rotation(bone, target)
			if offset.age >= offset.duration:
				_rotation_offsets.erase(role)
		var speed := rotation_vector(target * _rotation[role].inverse()) / dt
		_acceleration[role] = ((speed - _velocity[role]) / dt).limit_length(MAX_ANGULAR_ACCEL)
		_velocity[role] = speed
		_rotation[role] = target
		angular_speed_deg = maxf(angular_speed_deg, rad_to_deg(speed.length()))
	var pos := _rig.get_bone_pose_position(_hips)
	if not _position_offset.is_empty():
		var incoming := Vector3.ZERO
		if _position_offset.age == 0.0:
			incoming = (pos - _position_offset.target) / dt
		pos += _decay(_position_offset, dt, incoming, MAX_LINEAR_SPEED, MAX_LINEAR_ACCEL)
		_rig.set_bone_pose_position(_hips, pos)
		if _position_offset.age >= _position_offset.duration:
			_position_offset.clear()
	var speed := (pos - _position) / dt
	_linear_accel = ((speed - _linear_velocity) / dt).limit_length(MAX_LINEAR_ACCEL)
	_linear_velocity = speed
	_position = pos
	linear_speed = speed.length()


func snapshot() -> Dictionary:
	return {"enabled":enabled, "source":source, "remaining":_remaining, "duration":_duration,
			"angular_speed_deg":angular_speed_deg, "linear_speed":linear_speed, "corrected_bones":_rotation_offsets.keys()}

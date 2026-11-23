extends RefCounted
## Time-dependent gaze, respiration and balance. Outputs are offsets in anatomical axes.

const HEAD_LIMIT := Vector2(14.0, 8.0)
const EYE_LIMIT := Vector2(15.0, 10.0)

var attention := "user"
var target := Vector2.ZERO
var gaze := Vector2.ZERO
var head_degrees := Vector2.ZERO
var eye_degrees := Vector2.ZERO
var breath := 0.0
var balance := 0.0

var activity := "idle"
var emotion := "neutral"
var intensity := 0.0
var rng := RandomNumberGenerator.new()
var _fixation := Vector2.ZERO
var _dwell := 0.0
var _breath_phase := 0.0
var _breath_period := 4.1
var _breath_amplitude := 1.0
var _balance_target := 0.0
var _posture_hold := 0.0


func _init() -> void:
	_breath_phase = rng.randf_range(0.0, 1.0)
	_posture_hold = rng.randf_range(8.0, 18.0)


func set_context(new_activity: String, new_emotion: String, strength: float) -> void:
	activity = new_activity
	emotion = new_emotion
	intensity = clampf(strength, 0.0, 1.0) if is_finite(strength) else 0.0


func set_attention(mode: String, point := Vector2.ZERO) -> void:
	if mode not in ["user", "target", "away", "none"]:
		return
	var next := point.limit_length() if point.is_finite() else Vector2.ZERO
	if mode != attention or (mode == "target" and not next.is_equal_approx(target)):
		_dwell = 0.0
	attention = mode
	target = next


func advance(delta: float, pointer: Vector2, action: String, head_layer_weight: float) -> void:
	# A debugger pause or hidden window must not replay a backlog of procedural events.
	var dt := clampf(delta, 0.0, 0.25)
	_update_gaze(dt, pointer, head_layer_weight)
	var excitement := intensity if emotion in ["surprised", "angry", "anxious"] else 0.0
	_breath_phase += dt * (1.0 + excitement * 0.20) / _breath_period
	if _breath_phase >= 1.0:
		_breath_phase -= 1.0
		_breath_period = rng.randf_range(3.7, 4.8)
		_breath_amplitude = rng.randf_range(0.80, 1.0)
	breath = sin(_breath_phase * TAU) * _breath_amplitude
	if activity == "idle" and action == "idle":
		_posture_hold -= dt
		if _posture_hold <= 0.0:
			_balance_target = rng.randf_range(-1.0, 1.0)
			_posture_hold = rng.randf_range(12.0, 30.0)
		balance = lerpf(balance, _balance_target, 1.0 - exp(-dt * 0.65))
	else:
		balance = lerpf(balance, 0.0, 1.0 - exp(-dt * 2.0))


func _update_gaze(dt: float, pointer: Vector2, head_layer_weight: float) -> void:
	_dwell -= dt
	if _dwell <= 0.0:
		match attention:
			"user":
				_fixation = pointer.limit_length() if pointer.is_finite() else Vector2.ZERO
			"target":
				_fixation = target
			_:
				_fixation = Vector2.ZERO
		_dwell = rng.randf_range(0.11, 0.25)
	# A fixation stays still between samples. The eyes acquire it before the head.
	gaze = gaze.lerp(_fixation, 1.0 - exp(-dt * 5.5))
	var head_share := 1.0 - 0.80 * clampf(head_layer_weight, 0.0, 1.0)
	head_degrees = gaze * HEAD_LIMIT * head_share
	var eye_target := _fixation * Vector2(23.0, 14.0) - head_degrees
	eye_degrees = eye_degrees.lerp(eye_target.clamp(-EYE_LIMIT, EYE_LIMIT), 1.0 - exp(-dt * 28.0))

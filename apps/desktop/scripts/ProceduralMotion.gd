extends RefCounted
## Time-dependent gaze, respiration and balance. Outputs are offsets in anatomical axes.

const HEAD_LIMIT := Vector2(14.0, 8.0)
const EYE_LIMIT := Vector2(15.0, 10.0)

var attention := "user"
var target := Vector2.ZERO
var gaze := Vector2.ZERO
var head_degrees := Vector2.ZERO
var eye_degrees := Vector2.ZERO
var _eye_velocity := Vector2.ZERO
var breath := 0.0
var balance := 0.0
var idle_weight := 0.0
var head_drift := Vector2.ZERO
var relax := 0.0
var _scan := Vector2.ZERO
var _scan_target := Vector2.ZERO
var _scan_hold := 0.0
var _idle_clock := 0.0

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
	_randomize_clock()

func reset_seed(value: int) -> void:
	rng.seed = value
	gaze = Vector2.ZERO
	eye_degrees = Vector2.ZERO
	_eye_velocity = Vector2.ZERO
	head_degrees = Vector2.ZERO
	balance = 0.0
	_balance_target = 0.0
	_dwell = 0.0
	_fixation = Vector2.ZERO
	_scan = Vector2.ZERO
	_scan_target = Vector2.ZERO
	_idle_clock = 0.0
	idle_weight = 0.0
	_breath_period = 4.1
	_breath_amplitude = 1.0
	_randomize_clock()

func _randomize_clock() -> void:
	_scan_hold = rng.randf_range(1.8, 4.5)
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


func advance(delta: float, pointer: Vector2, action: String, head_layer_weight: float, gesture_weight := 0.0, micro_enabled := true, gaze_override := Vector2.INF) -> void:
	# A debugger pause or hidden window must not replay a backlog of procedural events.
	var dt := clampf(delta, 0.0, 0.25)
	var quiet := micro_enabled and activity == "idle" and action in ["idle", "rest", "attentive"]
	var quiet_goal := 1.0 - gesture_weight if quiet else 0.0
	idle_weight = lerpf(idle_weight, quiet_goal, 1.0 - exp(-dt * 4.0))
	_idle_clock += dt
	_scan_hold -= dt
	if _scan_hold <= 0.0:
		_scan_target = Vector2(rng.randf_range(-0.10, 0.10), rng.randf_range(-0.06, 0.06))
		_scan_hold = rng.randf_range(1.7, 4.5) / (1.0 + intensity * 0.3)
	_scan = _scan.lerp(_scan_target * idle_weight if attention == "user" else Vector2.ZERO, 1.0 - exp(-dt * 25.0))
	head_drift = Vector2(sin(_idle_clock * 0.57 + 0.31), sin(_idle_clock * 0.83)) * 0.32 * idle_weight
	relax = (0.70 + 0.18 * sin(_idle_clock * 0.61) + 0.12 * sin(_idle_clock * 0.27)) * idle_weight
	_update_gaze(dt, pointer, head_layer_weight, gaze_override)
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


func _update_gaze(dt: float, pointer: Vector2, head_layer_weight: float, override: Vector2) -> void:
	_dwell -= dt
	if _dwell <= 0.0:
		if override.is_finite():
			_fixation = override.limit_length()
		else:
			match attention:
				"user":
					_fixation = pointer.limit_length() if pointer.is_finite() else Vector2.ZERO
				"target":
					_fixation = target
				_:
					_fixation = Vector2.ZERO
		_dwell = rng.randf_range(0.11, 0.25)
	# A fixation stays still between samples. The eyes acquire it before the head.
	gaze = gaze.lerp(_fixation, 1.0 - exp(-dt * 4.8))
	var head_share := 1.0 - 0.80 * clampf(head_layer_weight, 0.0, 1.0)
	head_degrees = gaze * HEAD_LIMIT * head_share
	var eye_target := (_fixation + _scan) * Vector2(23.0, 14.0) - head_degrees
	eye_target = eye_target.clamp(-EYE_LIMIT, EYE_LIMIT)
	# A saccade accelerates into the new fixation. A first-order position lerp
	# would change angular velocity instantaneously at each new target.
	var remaining := dt
	while remaining > 0.00001:
		var step := minf(remaining, 1.0 / 240.0)
		var accel := ((eye_target - eye_degrees) * 2500.0 - _eye_velocity * 90.0).limit_length(17500.0)
		_eye_velocity = (_eye_velocity + accel * step).limit_length(440.0)
		eye_degrees = (eye_degrees + _eye_velocity * step).clamp(-EYE_LIMIT, EYE_LIMIT)
		remaining -= step

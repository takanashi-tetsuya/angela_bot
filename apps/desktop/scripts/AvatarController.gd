extends Node2D

var _talk_started := 0
var _pending_idle: Dictionary = {}


func _ready() -> void:
	var path := OS.get_environment("ANGELA_AVATAR_PATH")
	if path.is_empty():
		return
	if not path.is_absolute_path() or path.get_extension().to_lower() != "png" or not FileAccess.file_exists(path):
		push_warning("The custom avatar requires an existing local PNG.")
		return
	var image := Image.new()
	if image.load(path) != OK:
		push_warning("Could not read the custom avatar PNG.")
		return
	var sprite: Sprite2D = $Art/Sprite
	sprite.texture = ImageTexture.create_from_image(image)
	var fit := minf(36.0 / image.get_width(), 31.0 / image.get_height())
	sprite.scale = Vector2(fit, fit)
	sprite.position = -Vector2(image.get_size()) * fit / 2.0
	$Art/Expression.use_custom_sprite(sprite)


func apply_state(state: Dictionary) -> void:
	# A short answer can arrive with its following idle event in the same frame.
	# Let the user see one speaking cycle before returning to the resting pose.
	var animation: Variant = state.get("animation")
	if animation != null:
		_pending_idle = {}
	elif not _pending_idle.is_empty():
		_pending_idle.merge(state, true)
	if animation == "talk":
		_talk_started = Time.get_ticks_msec()
	elif animation == "idle" and $Motion.current_animation == &"talk":
		var cycle_msec := int($Motion.get_animation("talk").length * 1000)
		var remaining := cycle_msec - (Time.get_ticks_msec() - _talk_started)
		if remaining > 0:
			_pending_idle = state
			get_tree().create_timer(remaining / 1000.0).timeout.connect(_finish_speaking.bind(_talk_started))
			return
	_show_state(state)


func _finish_speaking(started: int) -> void:
	if started == _talk_started and not _pending_idle.is_empty():
		_show_state(_pending_idle)
		_pending_idle = {}


func _show_state(state: Dictionary) -> void:
	if state.get("animation") is String:
		$Motion.change_animation(state.animation)
	if state.get("expression") is String:
		$Art/Expression.change_expression(state.expression)
	var mouth: Variant = state.get("mouth_open")
	if mouth is float or mouth is int:
		$Art/Expression.set_mouth_open(clampf(float(mouth), 0.0, 1.0))

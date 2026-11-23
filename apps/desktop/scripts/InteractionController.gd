extends Control

signal clicked

const DRAG_THRESHOLD := 6.0

var _pressed := false
var _origin := Vector2.ZERO


func _gui_input(event: InputEvent) -> void:
	if event is InputEventMouseButton and event.button_index == MOUSE_BUTTON_LEFT:
		if event.pressed:
			_origin = event.position
			_pressed = true
		else:
			var is_click := _pressed and _origin.distance_to(event.position) < DRAG_THRESHOLD
			_pressed = false
			if is_click and Rect2(Vector2.ZERO, size).has_point(event.position):
				clicked.emit()
		accept_event()
	elif event is InputEventMouseMotion and _pressed and event.button_mask & MOUSE_BUTTON_MASK_LEFT:
		if _origin.distance_to(event.position) < DRAG_THRESHOLD:
			return
		# Wayland retains the button serial for the duration of the implicit grab.
		_pressed = false
		get_window().start_drag()
		accept_event()

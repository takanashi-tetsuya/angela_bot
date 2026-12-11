extends Control

signal clicked
signal dragging_changed(dragging: bool)

const DRAG_THRESHOLD := 6.0

var _pressed := false
var _origin := Vector2.ZERO
var dragging := false
var _native_drag := false


func set_native_drag(value: bool) -> void:
	_native_drag = value
	_set_dragging(value)


func _set_dragging(value: bool) -> void:
	if dragging != value:
		dragging = value
		dragging_changed.emit(value)


func _process(_delta: float) -> void:
	if dragging and not _native_drag and not Input.is_mouse_button_pressed(MOUSE_BUTTON_LEFT):
		_set_dragging(false)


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
		_set_dragging(true)
		get_window().start_drag()
		accept_event()

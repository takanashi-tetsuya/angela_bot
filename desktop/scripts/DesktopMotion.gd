extends Node
## The native bridge exposes one bounded walk and a matching compositor receipt.

signal walking_changed(walking: bool)
signal walk_progress(displacement: Vector2, seconds: float)
signal walk_finished(status: String, detail: String)
signal availability_changed(available: bool)
signal dragging_changed(dragging: bool)

const REQUEST_TIMEOUT_MS := 3700
var _channel := ""
var _available := true
var _ready_bridge := false
var _mapped := false
var _dragging := false
var _walking := false
var _ticket := 0
var _pending := false
var _requested_at := 0
var _poll_at := 0
var _distance := 0.0
var _targeted := false


func _ready() -> void:
	_channel = OS.get_environment("ANGELA_MOTION_DIR")
	if _channel.is_empty() or DisplayServer.get_name() != "Wayland" or not DirAccess.dir_exists_absolute(_channel):
		_channel = ""
		set_process(false)


func is_enabled() -> bool:
	return _ready_bridge


func has_target_mapping() -> bool:
	return _mapped


func is_walking() -> bool:
	return _walking


func set_available(value: bool) -> void:
	_available = value
	if not value:
		cancel_walk("user_interaction")


func inspection_directions(target: Dictionary) -> PackedVector2Array:
	if not _mapped or not FileAccess.file_exists(_channel.path_join("surface")):
		return []
	var surface: Variant = JSON.parse_string(FileAccess.get_file_as_string(_channel.path_join("surface")))
	if not surface is Dictionary or not target.get("display") is String or target.display != surface.get("display"):
		return []
	for key in ["x", "y", "width", "height"]:
		if typeof(surface.get(key)) not in [TYPE_FLOAT, TYPE_INT] or not is_finite(surface[key]):
			return []
	return project_fixations(target, Rect2(surface.x, surface.y, surface.width, surface.height))


static func project_fixations(target: Dictionary, surface: Rect2) -> PackedVector2Array:
	if not surface.has_area():
		return []
	if typeof(target.get("x")) not in [TYPE_FLOAT, TYPE_INT] or typeof(target.get("y")) not in [TYPE_FLOAT, TYPE_INT]:
		return []
	var point := Vector2(target.x, target.y)
	if not point.is_finite() or point.x < 0 or point.x > 1 or point.y < 0 or point.y > 1:
		return []
	var locations := PackedVector2Array([point])
	if target.has("box"):
		var box: Variant = target.box
		if not box is Array or box.size() != 4:
			return []
		for value: Variant in box:
			if typeof(value) not in [TYPE_FLOAT, TYPE_INT] or not is_finite(value) or value < 0 or value > 1:
				return []
		if box[0] >= box[2] or box[1] >= box[3] or point.x < box[0] or point.x > box[2] or point.y < box[1] or point.y > box[3]:
			return []
		# Inspect the interior along its longest apparent span, starting on the near side.
		var box_size := Vector2(box[2] - box[0], box[3] - box[1])
		var span := box_size / surface.size
		var axis := Vector2.RIGHT if span.x >= span.y else Vector2.DOWN
		var middle := Vector2(box[0], box[1]) + box_size * 0.5
		var eye := surface.position + surface.size * Vector2(0.5, 0.43)
		var toward_eye := -1.0 if (eye - middle).dot(axis) < 0 else 1.0
		var detail := axis * box_size * 0.30 * toward_eye
		locations.append(middle + detail)
		locations.append(middle - detail)
	var directions := PackedVector2Array()
	for location in locations:
		var offset := (location - surface.position) / surface.size - Vector2(0.5, 0.43)
		var ray := Vector3(offset.x, offset.y, 1.0).normalized()
		var direction := Vector2(ray.x, ray.y)
		if directions.is_empty() or directions[-1].distance_to(direction) >= 0.06:
			directions.append(direction)
	return directions


func request_walk() -> bool:
	return _request_motion({})


func request_approach(target: Dictionary) -> bool:
	return not target.is_empty() and _request_motion(target)


func _request_motion(target: Dictionary) -> bool:
	if not _ready_bridge or not _available or _dragging or _pending:
		return false
	_ticket += 1
	_distance = 0.0
	_targeted = not target.is_empty()
	var written := false
	if target.is_empty():
		written = _post("walk", "walk %d" % _ticket)
	elif not inspection_directions(target).is_empty():
		var request := {"ticket": _ticket, "x": target.x, "y": target.y, "display": target.display}
		if target.has("box"):
			request["box"] = target.box
		written = _post("approach", JSON.stringify(request))
	if not written:
		return false
	_requested_at = Time.get_ticks_msec()
	_pending = true
	return true


func cancel_walk(reason: String) -> void:
	if _pending:
		_post("cancel", "cancel")
		_finish("interrupted", reason)


func _post(kind: String, value: String) -> bool:
	var target := _channel.path_join(kind)
	var staging := target + ".tmp"
	var handle := FileAccess.open(staging, FileAccess.WRITE)
	if handle == null:
		return false
	handle.store_string(value)
	handle.close()
	return DirAccess.rename_absolute(staging, target) == OK


func _set_walking(value: bool) -> void:
	if value != _walking:
		_walking = value
		walking_changed.emit(value)


func _finish(status: String, detail: String) -> void:
	_pending = false
	_set_walking(false)
	walk_finished.emit(status, detail)


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if now < _poll_at:
		return
	_poll_at = now + 80
	var presence := _channel.path_join("presence")
	var ready := FileAccess.file_exists(presence) and Time.get_unix_time_from_system() - FileAccess.get_modified_time(presence) < 4.0
	var mapped := ready and FileAccess.file_exists(_channel.path_join("surface"))
	if ready != _ready_bridge or mapped != _mapped:
		_ready_bridge = ready
		_mapped = mapped
		availability_changed.emit(ready)
	var dragging := ready and FileAccess.get_file_as_string(presence) == "dragging"
	if _dragging != dragging:
		_dragging = dragging
		dragging_changed.emit(dragging)
	if not _pending:
		return
	var status_path := _channel.path_join("status")
	if FileAccess.file_exists(status_path):
		var fields := FileAccess.get_file_as_string(status_path).split(" ")
		if fields.size() == 2 and fields[0] == str(_ticket):
			match fields[1]:
				"walking":
					_set_walking(true)
					_read_progress()
				"completed", "completed_box", "completed_point":
					_read_progress()
					_finish("completed", {"completed":"compositor_confirmed", "completed_box":"box_kept_clear",
						"completed_point":"focus_kept_clear"}.get(fields[1]))
				"already_near", "already_near_box", "already_near_point":
					_finish("completed", fields[1])
				"interrupted", "unavailable":
					_finish(fields[1], "desktop_constraint")
	var timeout := 62000 if _targeted else REQUEST_TIMEOUT_MS
	if _pending and (not ready or now - _requested_at >= timeout):
		_post("cancel", "cancel")
		_finish("unavailable", "bridge_timeout")


func _read_progress() -> void:
	var path := _channel.path_join("progress")
	if not FileAccess.file_exists(path):
		return
	var fields := FileAccess.get_file_as_string(path).split(" ")
	if fields.size() != 4 or fields[0] != str(_ticket):
		return
	var delta := Vector2(fields[1].to_float(), fields[2].to_float())
	var distance := delta.length()
	var seconds := fields[3].to_float()
	if delta.is_finite() and distance <= (3600.01 if _targeted else 96.001) and distance > _distance and seconds > 0.0 and seconds <= (60.1 if _targeted else 3.1):
		_distance = distance
		walk_progress.emit(delta, seconds)

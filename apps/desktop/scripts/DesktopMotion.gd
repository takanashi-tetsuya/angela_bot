extends Node
## Local desktop integration. The avatar can request a walk, but cannot pick a window or a coordinate.

signal walking_changed(walking: bool)

const WALK_INTERVAL_MS := 30000
const REQUEST_TIMEOUT_MS := 3500
var autonomous_enabled := true
var _channel := ""
var _available := true
var _walking := false
var _pending := false
var _requested_at := 0
var _next_walk := 0
var _poll_at := 0


func _ready() -> void:
	_channel = OS.get_environment("ANGELA_MOTION_DIR")
	if _channel.is_empty() or DisplayServer.get_name() != "Wayland" or not DirAccess.dir_exists_absolute(_channel):
		_channel = ""
		set_process(false)
		return
	_next_walk = Time.get_ticks_msec() + WALK_INTERVAL_MS


func is_enabled() -> bool:
	return not _channel.is_empty()


func set_available(value: bool) -> void:
	if not value and _available and _channel != "" and (_pending or _walking):
		_post("cancel")
	_set_walking(_walking and value)
	_available = value
	if not value:
		_pending = false


func request_walk() -> bool:
	if _channel.is_empty() or not _available:
		return false
	if _pending or _walking:
		return true
	if not _post("walk"):
		return false
	_requested_at = Time.get_ticks_msec()
	_next_walk = _requested_at + WALK_INTERVAL_MS
	_pending = true
	return true


func _post(kind: String) -> bool:
	var target := _channel.path_join(kind)
	var staging := target + ".tmp"
	var handle := FileAccess.open(staging, FileAccess.WRITE)
	if handle == null:
		return false
	handle.store_string(kind)
	handle.close()
	return DirAccess.rename_absolute(staging, target) == OK


func _set_walking(value: bool) -> void:
	if value != _walking:
		_walking = value
		walking_changed.emit(value)


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if now < _poll_at:
		return
	_poll_at = now + 80
	if _pending:
		var status := _channel.path_join("status")
		var moving := FileAccess.file_exists(status) and FileAccess.get_file_as_string(status) == "walking"
		if now - _requested_at >= REQUEST_TIMEOUT_MS or (_walking and not moving):
			_pending = false
			_set_walking(false)
		elif moving:
			_set_walking(true)
	elif _available and autonomous_enabled and now >= _next_walk:
		_next_walk = now + WALK_INTERVAL_MS
		request_walk()

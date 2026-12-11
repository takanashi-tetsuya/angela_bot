extends RefCounted
## Only the latest sample from the launcher is retained. Return an unusable sentinel on disconnect.
const QUANTIZATION := 256.0
const STALE_MS := 2500
var _path := ""
var _poll_at := 0
var _last_sample := -STALE_MS
var _sequence := -1
var _relative := Vector2.INF


func _init() -> void:
	var directory := OS.get_environment("ANGELA_GAZE_DIR")
	if DisplayServer.get_name() == "Wayland" and not directory.is_empty():
		_path = directory.path_join("sample")


func position_in_window() -> Vector2:
	if _path.is_empty():
		return Vector2.INF
	var now := Time.get_ticks_msec()
	if now >= _poll_at:
		_poll_at = now + 50
		if FileAccess.file_exists(_path):
			var fields := FileAccess.get_file_as_string(_path).split(" ", false)
			if fields.size() == 3 and fields[0].is_valid_int() and fields[1].is_valid_int() and fields[2].is_valid_int():
				var seq := fields[0].to_int()
				if seq != _sequence:
					_sequence = seq
					_last_sample = now
					_relative = Vector2(fields[1].to_int(), fields[2].to_int()) / QUANTIZATION
	return _relative if now - _last_sample < STALE_MS else Vector2.INF

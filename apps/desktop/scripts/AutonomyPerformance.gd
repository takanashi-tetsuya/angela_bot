extends Node
## Translate negotiated, semantic actions to the production avatar and native movement bridge.

const BASE_POSES := {"idle": "idle", "sit": "seated", "rest": "rest", "stretch": "stretch"}
const REQUIRED_BONES := {"sit": ["hips", "leftUpperLeg", "rightUpperLeg"], "rest": ["spine"],
		"stretch": ["spine", "leftUpperArm", "rightUpperArm"], "walk": ["leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg"]}
const RECENT_LIMIT := 32
var active_id := ""
var active_action := ""
var _avatar
var _desktop
var _client
var _available := true
var _priority := 0
var _interruptible := true
var _ends_at := 0
var _scan_at := 0
var _recent := {}
var _started_detail := ""
var embodied = preload("res://scripts/EmbodiedSkills.gd").new()
var _is_skill := false
var _approach_target := {}
var _next_gaze_sample := 0.0
var _reflex_end := 0
var _last_tap := -10000
var _recent_taps := 0


func setup(avatar, desktop, client) -> void:
	_avatar = avatar
	_desktop = desktop
	_client = client
	embodied.setup(avatar)
	_desktop.walking_changed.connect(_on_walking)
	_desktop.walk_progress.connect(_on_walk_progress)
	_desktop.walk_finished.connect(_on_walk_finished)
	_desktop.availability_changed.connect(func(_ready: bool): publish_capabilities())
	_client.autonomy_availability_changed.connect(_on_negotiated)
	set_process(false)


func actions() -> Array[String]:
	var supported: Array[String] = []
	if not _avatar.model or not _avatar.motion.playback:
		return supported
	for action: String in BASE_POSES:
		if _avatar.motion.has_base(BASE_POSES[action]) and _rig_supports(action):
			supported.append(action)
	if _avatar.local_pose and _avatar.model.bones.has("head"):
		supported.append("observe")
	if _desktop.is_enabled() and _avatar.motion.has_base("walk") and _rig_supports("walk"):
		supported.append("walk")
	return supported


func _rig_supports(action: String) -> bool:
	for role: String in REQUIRED_BONES.get(action, []):
		if not _avatar.model.bones.has(role):
			return false
	return true


func publish_capabilities() -> void:
	if _client.autonomy_available:
		var skills: Array[String] = embodied.available()
		if not _desktop.has_target_mapping():
			skills.erase("turn_toward")
			skills.erase("point_at")
		elif "walk" in actions():
			skills.append("approach")
		_client.send_event("autonomy.ready", {"actions": actions(), "skills": skills})


func _on_negotiated(enabled: bool) -> void:
	if enabled:
		publish_capabilities()
	else:
		interrupt("disconnected")
		embodied.end()


func set_available(value: bool) -> void:
	_available = value
	if not value:
		interrupt("user_interaction")
		# A completed turn can leave the body facing the screen between skills.
		_avatar.skill_yaw = 0.0


func perform(data: Dictionary, skill_event := false) -> void:
	if not _client.autonomy_available:
		return
	var screen_target := {}
	if skill_event:
		if data.has("target") and not data.target is Dictionary:
			return
		screen_target = data.get("target", {})
		data = {"id": data.get("id"), "action": data.get("skill"), "duration": data.get("duration"),
			"target": "desktop", "priority": 65, "interruptible": true}
	if not data.get("id") is String:
		return
	var id: String = data.id
	if id.length() != 32:
		return
	for letter in id:
		if letter not in "0123456789abcdef":
			return
	if _recent.has(id):
		_client.send_event("autonomy.result", _recent[id])
		return
	if active_id == id:
		if not _started_detail.is_empty():
			_report(id, "started", _started_detail)
		return
	if not data.get("action") is String or not data.get("target") is String or not data.get("interruptible") is bool or typeof(data.get("duration")) not in [TYPE_FLOAT, TYPE_INT] or typeof(data.get("priority")) not in [TYPE_FLOAT, TYPE_INT]:
		_report(id, "unavailable", "invalid_request")
		return
	var action: String = data.get("action", "")
	if ((not skill_event and action not in actions()) or
			(skill_event and action != "approach" and action not in embodied.available()) or
			(skill_event and action == "approach" and "walk" not in actions())):
		_report(id, "unavailable", "unsupported_action")
		return
	var priority := int(data.get("priority", -1))
	var duration := float(data.get("duration", 0.0))
	var target: String = data.get("target", "")
	if float(priority) != float(data.priority) or priority < 0 or priority > 100 or not is_finite(duration) or duration < 1 or duration > 180 or target not in ["self", "user", "desktop", "room"]:
		_report(id, "unavailable", "invalid_request")
		return
	if not _available or _reflex_end > 0 or (not active_id.is_empty() and (not _interruptible or priority <= _priority)):
		_report(id, "unavailable", "busy")
		return
	interrupt("preempted")
	active_id = id
	active_action = action
	_is_skill = skill_event
	_priority = priority
	_interruptible = data.interruptible
	_scan_at = 0
	var now := Time.get_ticks_msec()
	_ends_at = now + roundi(duration * 1000)
	if skill_event:
		if screen_target.is_empty() and action in ["approach", "point_at", "turn_toward"]:
			_finish("unavailable", "target_required")
			return
		var directions := PackedVector2Array([Vector2(0, 0.35)])
		if not screen_target.is_empty():
			directions = _desktop.inspection_directions(screen_target)
			if directions.is_empty():
				_finish("unavailable", "display_unmapped")
				return
		if action != "approach":
			if not embodied.begin(action, directions):
				_finish("unavailable", "pose_busy")
				return
			_report(id, "started", "pose_active")
			set_process(true)
			return
		_approach_target = screen_target
		_next_gaze_sample = 0.0
		embodied.track_approach(directions[0])
	if action in ["walk", "approach"]:
		var accepted: bool = _desktop.request_approach(screen_target) if action == "approach" else _desktop.request_walk()
		if not accepted:
			_finish("unavailable", "desktop_constraint")
		else:
			set_process(true)
		return
	if action == "observe":
		if target == "user":
			_avatar.set_autonomous_attention("user")
		else:
			_avatar.set_autonomous_attention("target", Vector2(-0.70, -0.12))
			_scan_at = now + roundi(duration * 500)
	else:
		_avatar.set_autonomous_base(BASE_POSES[action])
		if _avatar.motion.action != BASE_POSES[action]:
			_finish("unavailable", "pose_busy")
			return
	_report(id, "started", "pose_active")
	set_process(true)


func _process(delta: float) -> void:
	var now := Time.get_ticks_msec()
	if _reflex_end > 0 and now >= _reflex_end:
		_reflex_end = 0
		embodied.end()
		if active_id.is_empty():
			set_process(false)
	if active_id.is_empty():
		return
	if _is_skill:
		embodied.update_target(delta)
	if active_action in ["walk", "approach"]:
		if now >= _ends_at:
			_desktop.cancel_walk("duration_elapsed")
		return
	if not _is_skill and active_action == "observe" and _scan_at > 0 and now >= _scan_at:
		_scan_at = 0
		_avatar.set_autonomous_attention("target", Vector2(0.65, 0.04))
	if now >= _ends_at and (not _is_skill or embodied.settled()):
		_finish("completed", "duration_elapsed")
	elif now > _ends_at + 3000:
		_finish("unavailable", "pose_timeout")


func touch(kind: String, working: bool) -> void:
	var focused := working or _is_skill or active_action in ["observe", "walk"] or absf(_avatar.skill_yaw) > 100.0
	var reaction := "startled" if focused else ("resist" if kind == "drag" else "curious")
	var now := Time.get_ticks_msec()
	if kind == "tap":
		_recent_taps = _recent_taps + 1 if now - _last_tap < 3500 else 1
		_last_tap = now
		if not focused:
			if _recent_taps >= 3:
				reaction = "resist"
			elif _recent_taps == 2 or _avatar.behavior.emotion in ["happy", "relaxed"]:
				reaction = "shy"
	interrupt("user_interaction")
	if embodied.react(reaction, kind):
		_reflex_end = now + 1200
		set_process(true)
		if _client.autonomy_available:
			_client.send_event("autonomy.touch", {"kind": kind, "reaction": reaction, "focused": focused})


func cancel(id: String) -> void:
	if id == active_id:
		interrupt("cancelled")


func interrupt(detail: String) -> void:
	if active_id.is_empty():
		return
	var walking := active_action in ["walk", "approach"]
	_finish("interrupted", detail)
	if walking:
		_desktop.cancel_walk(detail)


func _on_walking(moving: bool) -> void:
	if moving and active_action in ["walk", "approach"]:
		_report(active_id, "started", "compositor_confirmed")


func _on_walk_progress(_distance: Vector2, seconds: float) -> void:
	if active_action != "approach" or seconds < _next_gaze_sample:
		return
	_next_gaze_sample = seconds + 0.25
	var directions: PackedVector2Array = _desktop.inspection_directions(_approach_target)
	if directions.is_empty():
		embodied.end(false)
	else:
		embodied.track_approach(directions[0])


func _on_walk_finished(status: String, detail: String) -> void:
	if active_action in ["walk", "approach"]:
		if status == "completed" and _started_detail.is_empty() and detail.begins_with("already_near"):
			_report(active_id, "started", "at_target")
		_finish(status, detail)


func _finish(status: String, detail: String) -> void:
	var id := active_id
	var action := active_action
	active_id = ""
	active_action = ""
	_started_detail = ""
	set_process(false)
	if _is_skill:
		embodied.end(status != "completed")
		_approach_target = {}
		_is_skill = false
	elif action == "observe":
		_avatar.set_autonomous_attention("")
	elif BASE_POSES.has(action):
		_avatar.set_autonomous_base("")
	_report(id, status, detail)


func _report(id: String, status: String, detail: String) -> void:
	var payload := {"id": id, "status": status, "detail": detail}
	if status == "started":
		_started_detail = detail
	else:
		if _recent.size() >= RECENT_LIMIT:
			_recent.erase(_recent.keys()[0])
		_recent[id] = payload
	if _client.autonomy_available:
		_client.send_event("autonomy.result", payload)

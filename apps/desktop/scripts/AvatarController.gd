extends SubViewportContainer

signal speaking_changed

const Model = preload("res://scripts/AvatarModel.gd")
const LocalPose = preload("res://scripts/LocalPose.gd")
const PLACEHOLDER := "res://assets/characters/placeholder/observatory.glb"
const STATE_ACTION := {"idle": "idle", "thinking": "think", "working": "work", "speaking": "speak"}

@onready var motion = $World/Stage/Motion
@onready var face = $Expression
var local_pose
var model
var model_path := ""
var state := "idle"
var _speech_until := 0
var _pending_end := false
var _speech_active := false
var _target_action := "idle"
var _window_walking := false


func _ready() -> void:
	var path := OS.get_environment("ANGELA_AVATAR_PATH")
	if path.is_empty():
		path = PLACEHOLDER
	model = Model.new()
	if not model.load_file(path):
		push_warning("Could not load the selected rigged GLB or VRM. Using the public avatar.")
		model = Model.new()
		if not model.load_file(PLACEHOLDER):
			push_error("Could not load the bundled avatar.")
			return
		path = PLACEHOLDER
	model_path = path
	var stage: Node3D = $World/Stage
	stage.add_child(model.scene)
	var box: AABB = model.bounds(stage)
	var camera: Camera3D = $World/Camera
	camera.size = maxf(box.size.y, box.size.x / maxf(size.aspect(), 0.1)) * 1.12
	camera.position = box.get_center() + Vector3(0, 0, maxf(box.size.length() * 1.2, 1.0))
	motion.setup(model, $World/Stage/Tree)
	face.model = model
	local_pose = LocalPose.new()
	local_pose.model = model
	model.skeleton.add_child(local_pose)
	for argument in OS.get_cmdline_user_args():
		if argument.begins_with("--action="):
			set_action(argument.trim_prefix("--action="))
		elif argument.begins_with("--emotion="):
			face.set_emotion(argument.trim_prefix("--emotion="))


func _process(_delta: float) -> void:
	if local_pose:
		var direction := 2.0 * get_local_mouse_position() / size.max(Vector2.ONE) - Vector2.ONE
		local_pose.target_gaze = direction.clamp(-Vector2.ONE, Vector2.ONE)
	if _pending_end and Time.get_ticks_msec() >= _speech_until:
		_pending_end = false
		_speech_active = false
		_apply_motion()


func set_action(action: String) -> void:
	if action in motion.ACTIONS:
		_target_action = action
		_apply_motion()


func set_window_walking(active: bool) -> void:
	_window_walking = active
	_apply_motion()


func _apply_motion() -> void:
	var speaking := _speech_active or _target_action == "speak"
	if face.speaking != speaking:
		face.speaking = speaking
		speaking_changed.emit()
	if _window_walking:
		motion.set_action("walk")
	elif _speech_active and _target_action in ["idle", "think", "speak"]:
		motion.set_action("speak")
	else:
		motion.set_action(_target_action)


func reset_activity() -> void:
	_speech_active = false
	_pending_end = false
	state = "idle"
	face.set_emotion("neutral")
	set_action("idle")


func handle_event(kind: String, data: Dictionary) -> void:
	match kind:
		"avatar.emotion":
			face.set_emotion(data.get("emotion", "neutral"))
		"avatar.state":
			state = data.get("state", "idle")
			# Speaking can accompany a gesture or a walk.
			if state in STATE_ACTION and (state != "speaking" or _target_action in ["idle", "think", "speak"]):
				set_action(STATE_ACTION[state])
		"avatar.action":
			set_action(data.get("action", "idle"))
		"speech.start":
			_pending_end = false
			_speech_until = Time.get_ticks_msec() + 420
			_speech_active = true
			_apply_motion()
		"speech.end":
			_pending_end = true
			if _target_action == "speak":
				_target_action = "idle"

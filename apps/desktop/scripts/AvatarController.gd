extends TextureRect

signal speaking_changed

const Model = preload("res://scripts/AvatarModel.gd")
const ScreenGaze = preload("res://scripts/ScreenGaze.gd")
const LocalPose = preload("res://scripts/LocalPose.gd")
const SuitLights = preload("res://scripts/SuitLights.gd")
const PLACEHOLDER := "res://assets/characters/placeholder/observatory.glb"
const RENDER_SAMPLES_PER_PIXEL := 1.5
const STATE_ACTION := {"idle": "idle", "thinking": "think", "working": "work", "speaking": "speak"}

@onready var motion = $World/Stage/Motion
@onready var face = $Expression
var local_pose
var _screen_gaze := ScreenGaze.new()
var _eye_in_avatar := Vector2(0.5, 0.22)
var model
var model_path := ""
var state := "idle"
var _speech_until := 0
var _pending_end := false
var _speech_active := false
var _voice_playing := false
var _target_action := "idle"
var _window_walking := false


func _ready() -> void:
	texture = $World.get_texture()
	resized.connect(_resize_render_target)
	get_viewport().size_changed.connect(_resize_render_target)
	_resize_render_target()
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
	if model.bones.has("head"):
		var head: Vector3 = model.skeleton.get_bone_global_pose(model.bones["head"]).origin
		_eye_in_avatar = camera.unproject_position(model.skeleton.to_global(head)) / Vector2($World.size)
	motion.setup(model, $World/Stage/Tree)
	face.model = model
	local_pose = LocalPose.new()
	local_pose.model = model
	model.skeleton.add_child(local_pose)
	local_pose.suit_lights = SuitLights.new(model.meshes)
	for argument in OS.get_cmdline_user_args():
		if argument.begins_with("--action="):
			set_action(argument.trim_prefix("--action="))
		elif argument.begins_with("--emotion="):
			face.set_emotion(argument.trim_prefix("--emotion="))


func _resize_render_target() -> void:
	# Use the drawable's pixel scale, including fractional Wayland scaling.
	# TextureRect downsamples the result into the existing logical avatar rectangle.
	var to_pixels := get_viewport().get_final_transform() * get_global_transform_with_canvas()
	var samples := (size * to_pixels.get_scale().abs() * RENDER_SAMPLES_PER_PIXEL).ceil()
	$World.size = Vector2i(samples).max(Vector2i(2, 2))


func _process(_delta: float) -> void:
	if local_pose and local_pose.active:
		var pointer := get_local_mouse_position()
		var relative := _screen_gaze.position_in_window()
		if relative.is_finite():
			var in_viewport := relative * get_viewport_rect().size
			pointer = get_global_transform_with_canvas().affine_inverse() * in_viewport
		var offset := pointer - _eye_in_avatar * size
		# A bounded 3D sight-line preserves the angle even at distant screen corners.
		var gaze := Vector3(offset.x, offset.y, maxf(size.x * 0.4, 1.0)).normalized()
		local_pose.target_gaze = Vector2(gaze.x, gaze.y)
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
	var speaking := _speech_active or _voice_playing or _target_action == "speak"
	if face.speaking != speaking:
		face.speaking = speaking
		speaking_changed.emit()
	if _window_walking:
		motion.set_action("walk")
	elif (_speech_active or _voice_playing) and _target_action in ["idle", "think", "speak"]:
		motion.set_action("speak")
	else:
		motion.set_action(_target_action)
	if local_pose:
		local_pose.action = motion.action


func set_voice_mouth(weight: float) -> void:
	face.voice_mouth = clampf(weight, 0.0, 1.0)
	if not _voice_playing:
		_voice_playing = true
		_apply_motion()


func set_voice_pending() -> void:
	face.voice_mouth = 0.0
	_voice_playing = false
	_apply_motion()


func clear_voice_mouth() -> void:
	face.voice_mouth = -1.0
	if _voice_playing:
		_voice_playing = false
		_apply_motion()


func reset_activity() -> void:
	clear_voice_mouth()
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

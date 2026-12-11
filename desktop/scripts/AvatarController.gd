extends TextureRect

signal speaking_changed

const BehaviorBridge = preload("res://scripts/AvatarBehaviorBridge.gd")
const Model = preload("res://scripts/AvatarModel.gd")
const ScreenGaze = preload("res://scripts/ScreenGaze.gd")
const LocalPose = preload("res://scripts/LocalPose.gd")
const SuitLights = preload("res://scripts/SuitLights.gd")
const SpeechPerformance = preload("res://scripts/motion/SpeechPerformance.gd")
const PLACEHOLDER := "res://assets/characters/placeholder/observatory.glb"
const RENDER_SAMPLES_PER_PIXEL := 1.5
const STATE_ACTION := {"idle": "idle", "thinking": "think", "working": "work", "speaking": "speak"}

@onready var motion = $World/Stage/Motion
@onready var face = $Expression
var local_pose
var behavior := BehaviorBridge.new()
var _preview_gestures: Array[String] = []
var _preview_base := ""
var _preview_attention := ""
var _preview_target := Vector2.ZERO
var _screen_gaze := ScreenGaze.new()
var _eye_in_avatar := Vector2(0.5, 0.22)
var model
var model_path := ""
var state := "idle"
var _speech_until := 0
var _pending_end := false
var _speech_active := false
var _voice_playing := false
var voiced_gestures := false
var speech_performance := SpeechPerformance.new()
var _voice_context := {}
var _explain_after := -1
var _target_action := "idle"
var _window_walking := false
var _stride_world := 0.0
var _turn_pivot := Vector3.ZERO
var skill_yaw := 0.0
var _autonomous_attention := ""
var _autonomous_target := Vector2.ZERO
var _autonomous_base := ""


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
		push_warning("Could not load the selected character model. Using the public avatar.")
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
	_turn_pivot = stage.to_local(model.skeleton.to_global(model.skeleton.get_bone_global_rest(model.bones.hips).origin))
	if motion.has_base("walk"):
		_stride_world = motion.Gait.measure_stride(model, motion)
	face.model = model
	local_pose = LocalPose.new()
	local_pose.model = model
	local_pose.set_performance(motion)
	model.skeleton.add_child(local_pose)
	local_pose.suit_lights = SuitLights.new(model.meshes, model.pmx_materials)
	_sync_behavior()
	for argument in OS.get_cmdline_user_args():
		if argument.begins_with("--action="):
			var base := argument.trim_prefix("--action=")
			if motion.has_base(base):
				set_action(base)
			else:
				push_warning("Unknown base motion: " + base)
		elif argument.begins_with("--emotion="):
			handle_event("avatar.emotion", {"emotion": argument.trim_prefix("--emotion=")})


func _resize_render_target() -> void:
	# Use the drawable's pixel scale, including fractional Wayland scaling.
	# TextureRect downsamples the result into the existing logical avatar rectangle.
	var to_pixels := get_viewport().get_final_transform() * get_global_transform_with_canvas()
	var samples := (size * to_pixels.get_scale().abs() * RENDER_SAMPLES_PER_PIXEL).ceil()
	$World.size = Vector2i(samples).max(Vector2i(2, 2))


func _process(delta: float) -> void:
	if motion.desktop_gait.active or absf(angle_difference(deg_to_rad(motion.desktop_gait.yaw), deg_to_rad(skill_yaw))) > 0.000001:
		var turn := Basis(Vector3.UP, motion.desktop_gait.advance_yaw(delta, skill_yaw))
		$World/Stage.transform = Transform3D(turn, _turn_pivot - turn * _turn_pivot)
	if local_pose and local_pose.active:
		var pointer := get_local_mouse_position()
		var relative := _screen_gaze.position_in_window()
		if relative.is_finite():
			var in_viewport := relative * get_viewport_rect().size
			pointer = get_global_transform_with_canvas().affine_inverse() * in_viewport
		# The anchor follows the composed skeleton, including a lowered seated hip.
		var head: Vector3 = model.skeleton.get_bone_global_pose(model.bones.head).origin
		_eye_in_avatar = $World/Camera.unproject_position(model.skeleton.to_global(head)) / Vector2($World.size)
		local_pose.head_layer_weight = motion.layer_weight("head")
		var offset := pointer - _eye_in_avatar * size
		# A bounded 3D sight-line preserves the angle even at distant screen corners.
		var gaze := Vector3(offset.x, offset.y, maxf(size.x * 0.4, 1.0)).normalized()
		local_pose.target_gaze = Vector2(gaze.x, gaze.y)
	if _pending_end and Time.get_ticks_msec() >= _speech_until:
		_pending_end = false
		_speech_active = false
		_apply_motion()
	if _explain_after >= 0 and Time.get_ticks_msec() >= _explain_after:
		_explain_after = -1
		if not voiced_gestures and behavior.activity == "conversation" and motion.play_gesture("explain"):
			_preview_gestures.erase("explain")


func set_action(action: String) -> void:
	if motion.has_base(action):
		_target_action = action
		_apply_motion()


func target_action() -> String:
	return _target_action


func set_window_walking(active: bool) -> void:
	_window_walking = active
	motion.set_native_walking(active)
	_apply_motion()


func confirm_window_step(distance: Vector2, elapsed: float) -> void:
	var camera: Camera3D = $World/Camera
	var pixel_scale := camera.unproject_position(Vector3.RIGHT).distance_to(camera.unproject_position(Vector3.ZERO))
	pixel_scale *= size.x / float($World.size.x)
	var stride_px := _stride_world * pixel_scale * sin(deg_to_rad(motion.Gait.TURN_ANGLE))
	# A degenerate external clip has no measurable forward displacement.
	if stride_px < 1.0:
		stride_px = maxf(1.0, size.y * 0.42)
	motion.desktop_gait.confirm(distance, elapsed, stride_px, motion.get_animation("walk").length)


func set_autonomous_base(id: String) -> void:
	_autonomous_base = id
	_apply_motion()


func _apply_motion() -> void:
	var speaking := _speech_active or _voice_playing or _target_action == "speak"
	if face.speaking != speaking:
		face.speaking = speaking
		speaking_changed.emit()
	if _window_walking:
		motion.set_action("walk")
	elif not _preview_base.is_empty():
		motion.set_action(_preview_base)
	elif (_speech_active or _voice_playing) and _target_action in ["idle", "think", "speak"]:
		motion.set_action("speak")
	elif not _autonomous_base.is_empty() and state == "idle":
		motion.set_action(_autonomous_base)
	else:
		motion.set_action(_target_action)
	if local_pose:
		local_pose.action = motion.action


func set_voice_mouth(weight: float) -> void:
	face.voice_mouth = clampf(weight, 0.0, 1.0)
	if not _voice_playing:
		_voice_playing = true
		_apply_motion()


func begin_voice_performance(data: Dictionary, envelope: Array, duration: float) -> void:
	_voice_context = data.duplicate()
	speech_performance.begin(data, envelope, duration)
	_sync_behavior()


func advance_voice_performance(audible: float) -> void:
	speech_performance.advance(motion, audible)


func end_voice_performance(interrupted: bool, awaiting_segment := false) -> void:
	speech_performance.end(motion, interrupted, awaiting_segment)
	_voice_context = {}
	_sync_behavior()


func set_voice_pending() -> void:
	end_voice_performance(false, true)
	face.voice_mouth = 0.0
	_voice_playing = false
	_apply_motion()


func clear_voice_mouth(interrupted := false) -> void:
	end_voice_performance(interrupted)
	face.voice_mouth = -1.0
	if _voice_playing:
		_voice_playing = false
		_apply_motion()


func reset_activity() -> void:
	_explain_after = -1
	_preview_base = ""
	_preview_attention = ""
	_window_walking = false
	_preview_gestures.clear()
	motion.cancel_gestures()
	behavior = BehaviorBridge.new()
	_sync_behavior()
	clear_voice_mouth()
	_speech_active = false
	_pending_end = false
	state = "idle"
	set_action("idle")


func handle_event(kind: String, data: Dictionary) -> void:
	match kind:
		"chat.reply":
			if not voiced_gestures and behavior.activity == "conversation" and behavior.gesture_intensity > 0:
				var intent := SpeechPerformance.intent_for(data.get("text", ""), behavior.emotion)
				if intent != "beat":
					var id: String = motion.choose_gesture(intent, behavior.emotion)
					if motion.cue_gesture(id):
						_explain_after = -1
						_preview_gestures.erase(id)
		"avatar.behavior":
			var explaining := behavior.activity == "conversation" and behavior.gesture_intensity >= 0.5
			if behavior.read(data):
				_sync_behavior()
				# Allow an accompanying text cue to choose a specific gesture first.
				if not voiced_gestures and not explaining and behavior.activity == "conversation" and behavior.gesture_intensity >= 0.5:
					_explain_after = Time.get_ticks_msec() + 150
		"avatar.emotion":
			behavior.from_emotion(data.get("emotion", "neutral"))
			_sync_behavior()
		"avatar.state":
			if data.get("state") not in STATE_ACTION:
				return
			state = data.state
			_preview_base = ""
			behavior.from_state(state)
			_sync_behavior()
			# Speaking can accompany a gesture or a walk.
			if state != "speaking" or _target_action in ["idle", "think", "speak"]:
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


func _sync_behavior() -> void:
	if not local_pose:
		return
	var activity: String = behavior.activity if _voice_context.is_empty() else "conversation"
	var emotion: String = _voice_context.get("emotion", behavior.emotion)
	var intensity: float = _voice_context.get("intensity", behavior.intensity)
	local_pose.set_context(activity, emotion, intensity)
	face.set_context(activity, emotion, intensity)
	_sync_attention()


func _sync_attention() -> void:
	var attention := behavior.attention if _preview_attention.is_empty() else _preview_attention
	if not _autonomous_attention.is_empty() and _preview_attention.is_empty() and _voice_context.is_empty():
		local_pose.set_gaze_attention(_autonomous_attention, _autonomous_target)
	elif _preview_attention.is_empty() and _voice_context.has("gaze_target"):
		var target: Array = _voice_context.gaze_target
		local_pose.set_gaze_attention("target", Vector2(target[0], target[1]).limit_length())
	elif attention == "center":
		local_pose.set_gaze_attention("target", Vector2.ZERO)
	else:
		local_pose.set_gaze_attention(attention, _preview_target)


func set_autonomous_attention(mode: String, target := Vector2.ZERO) -> void:
	var changed_mode := mode != _autonomous_attention
	if not changed_mode and target.is_equal_approx(_autonomous_target):
		return
	_autonomous_attention = mode
	_autonomous_target = target
	if changed_mode:
		_sync_behavior()
	elif local_pose:
		_sync_attention()


func preview_motion(id: String) -> bool:
	if motion.has_base(id):
		_preview_base = id
		_apply_motion()
		return true
	if not motion.play_gesture(id):
		return false
	if id not in _preview_gestures:
		_preview_gestures.append(id)
	return true


func preview_attention(mode: String, target := Vector2.ZERO) -> void:
	if mode in ["user", "away", "target"] and target.is_finite():
		_preview_attention = mode
		_preview_target = target.limit_length(1.0)
		_sync_behavior()


func preview_reset() -> void:
	_preview_base = ""
	_preview_attention = ""
	for id in _preview_gestures:
		motion.cancel_gesture(id)
	_preview_gestures.clear()
	_sync_behavior()
	_apply_motion()


func motion_snapshot() -> Dictionary:
	var info: Dictionary = motion.snapshot()
	info["action"] = motion.action
	info["activity"] = behavior.activity if _voice_context.is_empty() else "conversation"
	info["emotion"] = _voice_context.get("emotion", behavior.emotion)
	info["intensity"] = _voice_context.get("intensity", behavior.intensity)
	info["attention"] = behavior.attention if _preview_attention.is_empty() else _preview_attention
	if _preview_attention.is_empty() and _voice_context.has("gaze_target"):
		info["attention"] = "target"
	var procedural: Dictionary = local_pose.debug_state() if local_pose else {}
	procedural.merge(face.debug_state())
	info["procedural"] = procedural
	info["speech_cue"] = speech_performance.last
	return info

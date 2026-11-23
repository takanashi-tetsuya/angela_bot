extends SceneTree
## Exercise the production rig, native playback clock and filtered OneShot weights.

const Avatar = preload("res://scenes/Avatar.tscn")
const STEP := 1.0 / 60.0

func _initialize() -> void:
	call_deferred("_run")


func _avatar():
	var avatar = Avatar.instantiate()
	root.add_child(avatar)
	avatar.local_pose.active = false
	avatar.motion.enable_transport()
	avatar.motion.set_process(false)
	return avatar


func _step(avatar, frames: int) -> void:
	for i in frames:
		avatar.motion._process(STEP)


func _bone(avatar, role: String) -> Quaternion:
	return avatar.model.skeleton.get_bone_pose_rotation(avatar.model.bones[role])


func _check_clock(avatar) -> void:
	var motion = avatar.motion
	assert(not motion.play_base("missing_clip"))
	motion.set_transition_duration(0.4)
	assert(motion.play_base("walk"))
	_step(avatar, 8)
	assert(motion.snapshot().base_from == "idle")
	_step(avatar, 25)
	assert(motion.snapshot().base_from == "")
	motion.pause_base()
	motion.seek_base(0.23)
	var clip: Animation = motion.get_animation("walk")
	var track := clip.find_track(motion.catalog.tracks_by_role.leftUpperLeg, Animation.TYPE_ROTATION_3D)
	var expected := clip.rotation_track_interpolate(track, 0.23)
	assert(_bone(avatar, "leftUpperLeg").angle_to(expected) < 0.002, "Seek must sample the rig immediately")
	_step(avatar, 7)
	assert(is_equal_approx(motion.transport_state().position, 0.23), "Pause must hold the selected frame")
	motion.set_playback_speed(2.0)
	assert(motion.play_base("walk"))
	_step(avatar, 3)
	assert(is_equal_approx(motion.transport_state().position, 0.33), "Resume must preserve phase at 2x")
	motion.set_looping(false)
	motion.seek_base(clip.length - STEP)
	_step(avatar, 12)
	assert(not motion.transport_state().playing and is_equal_approx(motion.transport_state().position, clip.length))
	assert(_bone(avatar, "leftUpperLeg").angle_to(clip.rotation_track_interpolate(track, clip.length)) < 0.002)
	assert(motion.play_base("walk"))
	_step(avatar, 3)
	assert(is_equal_approx(motion.transport_state().position, 0.10), "Replay after end starts at zero")
	motion.set_looping(true)
	motion.seek_base(clip.length - STEP)
	_step(avatar, 2)
	assert(is_equal_approx(motion.transport_state().position, 3.0 * STEP), "Native loop wraps")
	motion.stop_base()
	_step(avatar, 3)
	assert(motion.transport_state().base == "walk" and is_zero_approx(motion.transport_state().position))
	assert(_bone(avatar, "leftUpperLeg").angle_to(clip.rotation_track_interpolate(track, 0.0)) < 0.002)
	motion.set_transition_duration(-1.0)
	assert(is_equal_approx(motion.transport_state().transition, -1.0))


func _check_strength(avatar, reference) -> void:
	for twin in [avatar, reference]:
		twin.motion.set_transition_duration(0.0)
		twin.motion.play_base("walk")
		_step(twin, 6)
		twin.motion.pause_base()
	var role := "rightLowerArm"
	var neutral := _bone(reference, role)
	assert(avatar.motion.play_gesture("point"))
	_step(avatar, 36)
	var full := _bone(avatar, role)
	assert(full.angle_to(neutral) > 0.2, "A gesture must play on top of a paused base")
	assert(avatar.motion.layer_weight("upper") > 0.99)
	avatar.motion.set_layer_strength("upper", 0.0)
	assert(_bone(avatar, role).angle_to(neutral) < 0.002)
	avatar.motion.set_layer_strength("upper", 0.5)
	var half := _bone(avatar, role)
	assert(absf(half.angle_to(neutral) - half.angle_to(full)) < 0.03, "Half-strength must change the actual joint")
	assert(is_equal_approx(avatar.motion.layer_weight("upper"), 0.5))
	avatar.motion.set_layer_strength("upper", 1.0)
	assert(_bone(avatar, role).angle_to(full) < 0.002)
	assert(_bone(avatar, "leftUpperLeg").angle_to(_bone(reference, "leftUpperLeg")) < 0.002)
	avatar.motion.cancel_gesture("point")
	_step(avatar, 4)
	assert(avatar.motion.layer_weight("upper") > 0.0 and avatar.motion.layer_weight("upper") < 1.0)
	_step(avatar, 24)
	assert(_bone(avatar, role).angle_to(neutral) < 0.002 and not avatar.motion.has_gesture())


func _run() -> void:
	var clock_avatar = _avatar()
	var layered_avatar = _avatar()
	var reference = _avatar()
	await process_frame
	_check_clock(clock_avatar)
	_check_strength(layered_avatar, reference)
	print("Motion transport and blend weights passed")
	quit()

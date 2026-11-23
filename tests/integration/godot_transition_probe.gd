extends SceneTree
## The same driver also runs against revision 69bce93 for the legacy column.
const Avatar = preload("res://scenes/Avatar.tscn")
var modern: bool
var failures: Array[String] = []


func _initialize() -> void:
	call_deferred("_run")


func _expect(result: bool, detail: String) -> void:
	if not result:
		failures.append(detail)


func _avatar():
	var avatar = Avatar.instantiate()
	root.add_child(avatar)
	avatar.set_process(false)
	avatar.local_pose.set_motion_active(false)
	avatar.motion.enable_transport()
	avatar.motion.set_process(false)
	return avatar


func _angles(avatar) -> Array[Quaternion]:
	var values: Array[Quaternion] = []
	for role in ["rightUpperArm", "rightLowerArm", "leftUpperArm", "leftLowerArm"]:
		values.append(avatar.model.skeleton.get_bone_pose_rotation(avatar.model.bones[role]))
	return values


func _angular_vector(a: Quaternion, b: Quaternion) -> Vector3:
	var q := (a * b.inverse()).normalized()
	if q.w < 0.0: q = -q
	var v := Vector3(q.x, q.y, q.z)
	return v.normalized() * 2.0 * atan2(v.length(), q.w)


func _interrupt(fps: int, boundary: float, inertial: bool) -> Dictionary:
	var avatar = _avatar()
	await process_frame
	var motion = avatar.motion
	modern = motion.has_method("set_inertialization")
	if modern:
		motion.set_inertialization(inertial)
	var dt := 1.0 / fps
	for i in fps / 2: motion._process(dt)
	_expect(motion.play_gesture("wave"), "start wave")
	var prev := _angles(avatar)
	for i in roundi(boundary * fps):
		prev = _angles(avatar)
		motion._process(dt)
	var at_cut := _angles(avatar)
	var carry := ""
	if modern:
		_expect(motion.redirect_gesture("fold_arms"), "explicit redirect")
	else:
		if not motion.play_gesture("fold_arms"):
			motion.cancel_gesture("wave")
			carry = "fold_arms"
	var latency := -1.0
	var largest_step := 0.0
	var max_accel := 0.0
	var first_velocity_change := 0.0
	var actual := _angles(avatar)
	var last_v: Array[Vector3] = []
	for joint in at_cut.size():
		last_v.append(_angular_vector(at_cut[joint], prev[joint]) / dt)
		_expect(rad_to_deg(actual[joint].angle_to(at_cut[joint])) < 0.12, "zero-time pose discontinuity")
	var last := at_cut
	var start := Time.get_ticks_usec()
	for frame in ceili(0.60 * fps):
		if not carry.is_empty() and motion.play_gesture(carry): carry = ""
		motion._process(dt)
		if latency < 0.0 and motion.composer.lanes.upper.playing == "fold_arms":
			latency = (frame + 1) * dt
		var current := _angles(avatar)
		for joint in current.size():
			var v := _angular_vector(current[joint], last[joint]) / dt
			largest_step = maxf(largest_step, rad_to_deg(v.length() * dt))
			max_accel = maxf(max_accel, rad_to_deg(v.distance_to(last_v[joint]) / dt))
			if frame == 0:
				first_velocity_change = maxf(first_velocity_change, rad_to_deg(v.distance_to(last_v[joint])))
			last_v[joint] = v
		last = current
	var usec := float(Time.get_ticks_usec() - start) / ceili(0.60 * fps)
	_expect(latency >= 0.0, "incoming clip failed to start")
	avatar.free()
	return {"fps":fps, "cut":boundary, "inertial":inertial, "latency_s":latency,
			"max_step_deg":largest_step, "first_dv_deg_s":first_velocity_change, "max_accel_deg_s2":max_accel,
			"probe_us_per_frame":usec}


func _expired_outgoing_timer() -> void:
	var avatar = _avatar()
	await process_frame
	var motion = avatar.motion
	var dt := 1.0 / 60.0
	for frame in 30: motion._process(dt)
	motion.redirect_gesture("wave")
	for frame in 33: motion._process(dt)
	motion.redirect_gesture("fold_arms")
	var old := _angles(avatar)
	for frame in 100:
		motion._process(dt)
		var now := _angles(avatar)
		# The outgoing wave's original end falls inside the incoming fold. A
		# reused active OneShot keeps obsolete timers unless ABORT was consumed.
		if frame > 35 and frame < 90:
			_expect(motion.layer_weight("upper") > 0.98, "old wave timer modified the folded arms")
			for joint in now.size():
				_expect(now[joint].angle_to(old[joint]) < deg_to_rad(12.0), "expired take caused a pose jump")
		if frame == 76:
			_check_fold_hold(avatar)
		old = now
	avatar.free()


func _check_fold_hold(avatar) -> void:
	var rig: Skeleton3D = avatar.model.skeleton
	var bones: Dictionary = avatar.model.bones
	var left := rig.get_bone_global_pose(bones.leftUpperArm).origin
	var right := rig.get_bone_global_pose(bones.rightUpperArm).origin
	var lateral := (left - right).normalized()
	for side: String in ["left", "right"]:
		var lower: int = bones[side + "LowerArm"]
		var upper: int = bones[side + "UpperArm"]
		# The placeholder has no wrist joint. Its forearm mesh points along the
		# same rest direction as the upper arm, and must turn toward the chest.
		var axis := rig.get_bone_global_rest(lower).origin - rig.get_bone_global_rest(upper).origin
		var direction := rig.get_bone_global_pose(lower).basis * rig.get_bone_global_rest(lower).basis.inverse() * axis
		var inward := -lateral if side == "left" else lateral
		_expect(direction.normalized().dot(inward) > 0.65, "folded forearm must turn inward: " + side)
	if not bones.has_all(["leftHand", "rightHand"]):
		return
	var a := rig.get_bone_global_pose(bones.leftHand).origin
	var b := rig.get_bone_global_pose(bones.rightHand).origin
	var mid := (a + b) * 0.5
	var chest := rig.get_bone_global_pose(bones.chest).origin
	var up := (rig.get_bone_global_pose(bones.neck).origin - rig.get_bone_global_pose(bones.hips).origin).normalized()
	var front := lateral.cross(up).normalized()
	var width := left.distance_to(right)
	_expect((a - b).dot(lateral) < -0.08 * width, "both forearms must overlap across the chest")
	_expect((b - a).dot(up) > 0.10 * width, "one wrist must clear the other")
	_expect((mid - chest).dot(up) > 0.0 and (mid - chest).dot(front) > 0.35 * width, "fold belongs in front of upper torso")


func _selection_and_recapture() -> void:
	var avatar = _avatar()
	await process_frame
	var motion = avatar.motion
	motion._process(0.02)
	var required: Array = []
	if avatar.model.bones.has("rightFoot"):
		required = ["rightFoot"]
		_expect("rightFoot" in motion.contacts(), "standing contact")
	else:
		_expect("rightFoot" not in motion.contacts(), "a missing foot cannot support a pin")
		_expect(motion.choose_gesture("point", "curious", ["rightFoot"]).is_empty(), "reject unavailable contact")
	var id: String = motion.choose_gesture("point", "curious", required)
	_expect(id == "point" and motion.gesture_lead(id) > 0.0 and motion.cue_gesture(id), "semantic + pose selection")
	for i in 4: motion._process(0.01)
	_expect(motion.choose_gesture("point", "curious") == "", "repeat suppressed")
	# Same local orientation with different incoming angular velocities. The
	# production selector must prefer the sample closest to the measured rig.
	var target = motion.catalog.entries.point
	var original: Array[Dictionary] = target.entry_features
	var q: Quaternion = motion.transition.local_rotation("rightUpperArm")
	var speed: Vector3 = motion.transition.angular_velocity("rightUpperArm")
	var alternatives: Array[Dictionary] = [
		{"time":0.0, "rotations":{"rightUpperArm":q}, "velocities":{"rightUpperArm":speed + Vector3.UP * 5}},
		{"time":0.1, "rotations":{"rightUpperArm":q}, "velocities":{"rightUpperArm":speed}}]
	target.entry_features = alternatives
	_expect(is_equal_approx(motion.selector.best_entry(target, motion.transition).time, 0.1), "angular velocity changes entry selection")
	target.entry_features = original
	var before := _angles(avatar)
	_expect(motion.redirect_gesture("wave"), "redirect while point is settling")
	_expect(motion.redirect_gesture("fold_arms"), "two cuts before the next tree advance")
	var after := _angles(avatar)
	for i in before.size(): _expect(before[i].angle_to(after[i]) < 0.002, "recaptured joint")
	for i in 70: motion._process(0.01)
	_expect(motion.snapshot().transition.corrected_bones.is_empty(), "finite settling time")
	var stale := ""
	if not required.is_empty():
		stale = motion.choose_gesture("question", "curious", required)
		_expect(not stale.is_empty(), "prepare cue before leaving support")
	motion.play_base("walk")
	if not stale.is_empty():
		_expect(not motion.cue_gesture(stale), "contact lost while cue pending")
	_expect(motion.choose_gesture("point", "neutral", ["leftFoot"]) == "", "required contact unavailable")
	for clip_id in ["idle", "formal_walk"]:
		var clip: Animation = motion.get_animation(clip_id)
		for track in clip.get_track_count():
			if clip.track_get_type(track) == Animation.TYPE_ROTATION_3D:
				var first: Quaternion = clip.track_get_key_value(track, 0)
				var last: Quaternion = clip.track_get_key_value(track, clip.track_get_key_count(track) - 1)
				_expect(first.angle_to(last) < 0.001, "seam closed: " + clip_id)
	var spec = motion.catalog.entries["fold_arms"]
	_expect(not spec.exit_features.rotations.is_empty() and spec.entry_features.size() == 3, "retargeted endpoints")
	avatar.free()


func _phase_metadata() -> void:
	var metadata = preload("res://scripts/motion/MotionMetadata.gd").new()
	var clip := {"id":"phase_check", "layer":"upper", "duration":1.0,
			"mask":["rightLowerArm"], "tracks":{"rightLowerArm":[[0.0,0,0,0]]}}
	_expect(metadata.read(clip), "default phases are valid")
	_expect(metadata.read(clip.merged({"phases":[0.10,0.35,0.70]})), "authored phases are valid")
	for markers in [[0.0,0.30,0.70], [0.20,0.20,0.70], [0.20,0.70,0.70],
			[0.20,0.70,1.0], [1.0,1.0,1.0], [0.60,0.20,0.85]]:
		_expect(not metadata.read(clip.merged({"phases":markers})), "zero-length or reversed phase accepted: " + str(markers))


func _run() -> void:
	var trials: Array = []
	for fps in [30, 60, 144]:
		for boundary in [0.24, 0.52, 0.90]:
			trials.append(await _interrupt(fps, boundary, false))
			if modern:
				trials.append(await _interrupt(fps, boundary, true))
	if modern:
		_phase_metadata()
		await _expired_outgoing_timer()
		await _selection_and_recapture()
	print("TRANSITIONS ", JSON.stringify(trials))
	for message in failures: printerr(message)
	quit(1 if not failures.is_empty() else 0)

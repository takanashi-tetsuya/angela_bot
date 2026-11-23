extends SceneTree
## This driver can also run unchanged against an archived production Avatar.
const Diagnostics = preload("res://playground/quality/PoseDiagnostics.gd")
const Sequence = preload("res://playground/quality/QualitySequence.gd")
var report := {}
var dt := 0.0
var observer
var frame_index := -1
var trace_bone := ""
var trace: Array = []


func _initialize() -> void:
	call_deferred("_run")


func _record_frame(avatar) -> void:
	observer.sample(dt)
	if not trace_bone.is_empty() and observer.indices.has(trace_bone):
		var state: Dictionary = avatar.motion.snapshot()
		trace.append([frame_index, observer.clock, observer.pose[trace_bone],
			observer.velocity.get(trace_bone,0),state.gestures.upper, state.weights.upper,
			state.get("transition",{}).get("remaining",0)])


func _run() -> void:
	var fps := OS.get_environment("ANGELA_QUALITY_FPS").to_int()
	if fps < 1:
		quit(2)
		return
	dt = 1.0 / fps
	trace_bone = OS.get_environment("ANGELA_QUALITY_TRACE")
	var mode := OS.get_environment("ANGELA_QUALITY_MODE")
	var ids := OS.get_environment("ANGELA_QUALITY_CASES").split(",", false)
	for case_name in ids:
		trace = []
		var id: String = case_name.left(1)
		var avatar = load("res://scenes/Avatar.tscn").instantiate()
		root.add_child(avatar)
		avatar.get_node("FrameRate").set_process(false)
		avatar.get_node("FrameRate").set_process_input(false)
		avatar.motion.enable_transport()
		if avatar.motion.has_method("set_inertialization"):
			avatar.motion.set_inertialization(mode != "crossfade")
		Sequence.prepare(avatar)
		for i in ceili(0.5*fps):
			await process_frame
		frame_index = -1
		observer = Diagnostics.new()
		observer.bind(avatar)
		var measure := OS.get_environment("ANGELA_QUALITY_TIMING_ONLY") != "1"
		if measure:
			avatar.model.skeleton.skeleton_updated.connect(observer.capture)
		var seq := Sequence.new()
		var interruption := 0.55
		if case_name == "C_early":
			interruption = 0.20
		if case_name == "C_late":
			interruption = 1.10
		seq.start(id, "", "", interruption)
		var frames := roundi(seq.duration * fps)
		for i in frames:
			frame_index = i
			seq.step(avatar, dt)
			await process_frame
			if measure:
				_record_frame(avatar)
		frame_index = -1
		var result: Dictionary = observer.report()
		result["events"] = seq.history
		result["frames"] = frames
		if not trace_bone.is_empty():
			result["trace"] = trace
		result["model"] = avatar.model_path.get_file()
		result["bones"] = avatar.model.skeleton.get_bone_count()
		report[case_name] = result
		if measure:
			avatar.model.skeleton.skeleton_updated.disconnect(observer.capture)
		observer = null
		avatar.free()
		await process_frame
	print("QUALITY_REPORT ", JSON.stringify(report))
	quit()

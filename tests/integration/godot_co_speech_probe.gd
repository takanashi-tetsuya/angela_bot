extends SceneTree

const CueTrack = preload("res://scripts/motion/SpeechPerformance.gd")

func _initialize() -> void:
	call_deferred("_exercise")

func _exercise() -> void:
	var avatar = load("res://scenes/Avatar.tscn").instantiate()
	root.add_child(avatar)
	avatar.get_node("FrameRate").set_process(false)
	avatar.voiced_gestures = true
	var path := OS.get_environment("ANGELA_TEST_SPEECH_CUE")
	var data: Dictionary = JSON.parse_string(FileAccess.get_file_as_string(path))
	var audio: Array = data.mouth
	var duration: float = data.duration
	var performance: Dictionary = data.performance
	assert(CueTrack.valid(performance, duration))
	for emotion in ["soft", "excited"]:
		assert(CueTrack.valid({"text":"聞こえたわ。", "emotion":emotion, "intensity":0.75}, duration))
	assert(not CueTrack.valid({"text":"bad", "intensity":1, "emotion":"happy", "marks":[42]}, duration))
	var expected_intent := String(data.intent)
	var planned := CueTrack.plan(performance, audio, duration)
	assert(planned.size() == 1 and planned[0].intent == expected_intent)
	assert(CueTrack.plan({"text":"Why?", "emotion":"curious"}, [0, 0, 0], 0.12).is_empty())
	var quiet := CueTrack.plan({"text":"OK.", "emotion":"neutral"}, [0.5, 0.5], 0.08)
	assert(quiet.is_empty())
	var marks := {"text":"ここを見て。", "emotion":"neutral", "intensity":0.8,
			"marks":[{"time":0.6,"intent":"beat"},{"time":1.3,"intent":"point"}]}
	assert(CueTrack.plan(marks, audio, duration)[0] == {"time":1.3,"intent":"point","timing":"provided","emotion":"neutral"})
	var fps := OS.get_environment("ANGELA_CUE_FPS").to_int()
	avatar.handle_event("avatar.state", {"state":"speaking"})
	avatar.begin_voice_performance(performance, audio, duration)
	avatar.set_voice_mouth(0.2)
	for i in ceili(duration * fps):
		avatar.advance_voice_performance(float(i) / fps)
		if not avatar.speech_performance.last.is_empty():
			break
		await process_frame
	var cue: Dictionary = avatar.speech_performance.last
	assert(not cue.is_empty() and cue.accepted and cue.intent == expected_intent and cue.timing == "estimated", str(cue))
	assert(absf(cue.started - maxf(0, cue.target - cue.lead)) <= 1.01 / fps, str(cue))
	var lane: String = avatar.motion.catalog.entries[cue.clip].layer
	assert(avatar.motion.composer.lanes[lane].playing == cue.clip)
	# Check the actual OneShot clock as it passes the authored stroke marker.
	var clip = avatar.motion.catalog.entries[cue.clip]
	var elapsed: float = cue.started
	while elapsed < cue.started + cue.lead:
		await process_frame
		elapsed += 1.0 / fps
	var marker_error: float = absf(avatar.motion.composer.lanes[lane].position() - clip.stroke_peak_seconds())
	assert(marker_error < 2.1 / fps, "Stroke clock error in seconds: %f" % marker_error)
	cue["stroke_error_s"] = marker_error
	assert(avatar.local_pose.dynamics.emotion == performance.emotion)
	avatar.set_voice_pending() # The next PCM segment may take seconds to synthesize.
	avatar.clear_voice_mouth(true)
	assert(avatar.speech_performance.pending.is_empty())
	for i in ceili(0.32 * fps):
		await process_frame
	assert(avatar.motion.composer.lanes[lane].playing != cue.clip)
	avatar.reset_activity()
	assert(avatar.motion_snapshot().activity == "idle")
	print("SPEECH_CUE ", JSON.stringify(cue))
	quit()

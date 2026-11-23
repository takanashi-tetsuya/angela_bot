extends RefCounted
## Timed high-level commands used by the Playground and the headless replay.
## A fixed target stands in for the cursor, so a run needs no mouse or desktop.

const TITLES := {"A": "注視與指向", "B": "對話情緒轉換", "C": "揮手中斷為抱胸", "D": "連續五個手勢", "E": "長待機與短對話"}
const EVENTS := {
	"A": [[0.0,"state","idle"], [0.5,"look",[0.68,-0.22]], [1.2,"motion","point"], [2.8,"look",[0,0]]],
	"B": [[0.0,"state","speaking"], [0.25,"mood","neutral"], [1.2,"mood","angry"], [2.25,"mood","surprised"], [3.7,"mood","neutral"], [4.2,"state","idle"]],
	"C": [[0.0,"motion","wave"], [0.55,"motion","fold_arms"]],
	"D": [[0.0,"motion","wave"], [0.55,"motion","fold_arms"], [1.2,"motion","palm_up"], [1.9,"motion","point"], [2.5,"motion","shrug"]],
	"E": [[0.0,"state","idle"], [35.0,"state","speaking"], [35.1,"mood","happy"], [37.5,"mood","neutral"], [38.0,"state","idle"]],
}
const LENGTH := {"A": 4.0, "B": 5.2, "C": 3.6, "D": 4.4, "E": 65.0}
var events: Array
var id := ""
var elapsed := 0.0
var duration := 0.0
var history: Array = []
var _cursor := 0
var _speech_start := -1.0
# Reproducible synthetic 40 ms mouth-energy bins, not audio or labelled words.
const MOUTH_FRAME_S := 0.04
const MOUTH := [0.0,0.12,0.48,0.82,0.42,0.06,0.02,0.15,0.51,0.72,0.31,0.0,0.0,0.27,0.62,0.33,0.04,0.0]
const TEXT := {"neutral":"Let me explain.","angry":"No, this is important!", "surprised":"Really?", "happy":"That is good news!"}


static func prepare(avatar) -> void:
	avatar.preview_attention("target", Vector2.ZERO)
	if avatar.has_method("begin_voice_performance"):
		avatar.voiced_gestures = true
	if avatar.local_pose.has_method("reset_seed"):
		avatar.local_pose.reset_seed(7129)
	else:
		avatar.local_pose.dynamics.rng.seed = 7129
		avatar.local_pose.dynamics._init()
	avatar.face._rng.seed = 911
	avatar.face._next_blink = 2.75


func start(name: String, first := "", second := "", when := 0.55) -> void:
	id = name
	if name == "pair":
		events = [[0.0,"motion",first], [when,"motion",second]]
		duration = when + 4.0
	else:
		events = EVENTS[name].duplicate(true)
		duration = LENGTH[name]
		if name == "C":
			events[1][0] = when
			duration = maxf(duration, when + 1.2)
	_cursor = 0
	elapsed = 0.0
	history.clear()
	_speech_start = -1.0


func step(avatar, delta: float) -> bool:
	if id.is_empty():
		return false
	while _cursor < events.size() and events[_cursor][0] <= elapsed + 0.000001:
		var event: Array = events[_cursor]
		apply(avatar, event[1], event[2])
		_cursor += 1
	if _speech_start >= 0:
		var playhead := elapsed - _speech_start
		if playhead >= MOUTH.size() * MOUTH_FRAME_S:
			avatar.clear_voice_mouth()
			_speech_start = -1.0
		else:
			avatar.set_voice_mouth(MOUTH[mini(floori(playhead / MOUTH_FRAME_S),MOUTH.size()-1)])
			if avatar.has_method("advance_voice_performance"):
				avatar.advance_voice_performance(playhead)
	elapsed += delta
	return elapsed < duration


func apply(avatar, command: String, value: Variant) -> bool:
	var accepted := true
	match command:
		"motion":
			if avatar.motion.has_base(value):
				accepted = avatar.motion.play_base(value)
				if accepted:
					avatar.set_action(value)
			elif avatar.motion.has_method("redirect_gesture"):
				accepted = avatar.motion.redirect_gesture(value)
			else:
				# Archived releases use their own production priority rules.
				accepted = avatar.motion.play_gesture(value)
		"look":
			avatar.preview_attention("target", Vector2(value[0], value[1]))
		"state":
			avatar.handle_event("avatar.state", {"state": value})
		"mood":
			avatar.handle_event("avatar.behavior", {"activity":"conversation", "emotion":value,
				"intensity":0.0 if value == "neutral" else 0.85, "attention":"user", "gesture_intensity":0.65})
			_speech_start = elapsed
			if avatar.has_method("begin_voice_performance"):
				avatar.begin_voice_performance({"text":TEXT.get(value,"Hello."), "emotion":value,
					"intensity":0.85}, MOUTH, MOUTH.size()*MOUTH_FRAME_S)
		_:
			accepted = false
	history.append({"t":snappedf(elapsed,0.0001), "command":command, "value":value, "accepted":accepted})
	return accepted

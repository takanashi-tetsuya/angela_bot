extends RefCounted
## All times are seconds from the start of one audible PCM segment. A cue holds
## its acoustic target and the preparation time of the actual retargeted clip.

const FRAME := 0.04 # Same envelope as lipsync.mouth_frames().
const MIN_GAP := 1.55
const INTENTS := ["beat", "emphasis", "question", "negation", "explanation", "surprise", "point"]
const WORDS := {
	"negation": ["不是", "不能", "不行", "并非", "並非", "いいえ", "違う", "違います", "ません", "じゃない", "ないで", "don't", "do not", "no,", "not "],
	"point": ["這裡", "这里", "那邊", "那边", "こちら", "あそこ", "ここを", "over there", "right here"],
	"question": ["？", "?", "ですか", "為什麼", "为什么"],
	"surprise": ["まさか", "びっくり", "竟然", "居然", "wow", "surpris"],
	"explanation": ["因為", "因为", "例如", "つまり", "たとえば", "because", "for example"],
	"emphasis": ["！", "!", "重要", "大切", "特に", "行こう", "出发", "出發", "important"],
}

var pending: Array[Dictionary] = []
var last := {}
var _prepared := {}
var _owned := {}

static func valid(data: Dictionary, duration: float) -> bool:
	if data.is_empty(): # A client talking to an older desktop server.
		return true
	if not data.get("text") is String or data.text.length() > 120:
		return false
	if data.get("emotion") not in preload("res://scripts/AvatarBehaviorBridge.gd").EMOTIONS:
		return false
	var strength: Variant = data.get("intensity")
	if not (strength is float or strength is int) or not is_finite(strength) or strength < 0 or strength > 1:
		return false
	var target: Variant = data.get("gaze_target", [0, 0])
	if not target is Array or target.size() != 2 or not target.all(func(v):
			return (v is float or v is int) and is_finite(v) and absf(v) <= 1.0):
		return false
	if (data.has("intent") and data.intent not in INTENTS) or not data.get("gesture", "") is String:
		return false
	var marks: Variant = data.get("marks", [])
	if not marks is Array or marks.size() > 64:
		return false
	for mark in marks:
		if not mark is Dictionary or mark.get("intent") not in INTENTS:
			return false
		var time: Variant = mark.get("time")
		if not (time is float or time is int) or not is_finite(time) or time < 0 or time >= duration:
			return false
	return true


static func intent_for(text: String, emotion: String) -> String:
	var lower := text.to_lower()
	if lower.strip_edges().trim_suffix(".").trim_suffix("!") == "no":
		return "negation"
	for intent: String in WORDS:
		for token: String in WORDS[intent]:
			if lower.contains(token):
				return intent
	if emotion in ["surprised", "confused", "curious", "angry"]:
		return {"surprised":"surprise", "confused":"question", "curious":"question", "angry":"emphasis"}[emotion]
	return "beat"


## Look for a voiced accent in the estimated clause span. A rise after a pause
## has extra salience. The midpoint prior only breaks ties among voiced frames.
static func _accent(mouth: Array, start: float, end: float) -> float:
	var first := maxi(0, floori(start / FRAME))
	var until := mini(mouth.size(), ceili(end / FRAME))
	var best_score := 0.0
	var best := -1.0
	for i in range(first, until):
		var energy := float(mouth[i])
		if energy < 0.08:
			continue
		var onset := maxf(0, energy - float(mouth[maxi(0, i - 2)]))
		var moment := (i + 0.5) * FRAME
		var distance := absf(moment - lerpf(start, end, 0.5)) / maxf(end - start, FRAME)
		var score := energy + 0.45 * onset - 0.12 * distance
		if score > best_score:
			best_score = score
			best = moment
	return clampf(best, start, end) if best >= 0.0 else -1.0


static func _importance(cue: Dictionary) -> int:
	if not cue.get("gesture", "").is_empty():
		return 3
	if cue.intent == "beat":
		return 0
	return 2 if cue.intent in ["point", "negation", "surprise"] else 1


static func plan(data: Dictionary, mouth: Array, duration: float) -> Array[Dictionary]:
	var result: Array[Dictionary] = []
	if duration <= 0 or mouth.is_empty():
		return result
	var emotion: String = data.get("emotion", "neutral")
	var text: String = data.get("text", "")
	var marks: Array = data.get("marks", [])
	for mark: Dictionary in marks:
		var time := float(mark.get("time", -1.0))
		if time >= 0.0 and time < duration and mark.get("intent") in INTENTS:
			result.append({"time":time, "intent":mark.intent, "timing":"provided", "emotion":emotion})
	if result.is_empty():
		var clauses := RegEx.new()
		clauses.compile("[^。！？.!?\\n]+[。！？.!?]*")
		for part: RegExMatch in clauses.search_all(text):
			var start := duration * float(part.get_start()) / text.length()
			var end := duration * float(part.get_end()) / text.length()
			var time := _accent(mouth, start, end)
			if time < 0.0:
				continue
			var intent := intent_for(part.get_string(), emotion)
			# Most short neutral utterances need only a speaking face.
			if intent == "beat" and (end - start < 2.6 or float(data.get("intensity", 0.0)) < 0.35):
				continue
			result.append({"time":time, "intent":intent, "timing":"estimated", "emotion":emotion})
	result.sort_custom(func(a, b): return a.time < b.time)
	if data.has("gesture") or data.has("intent"):
		var accent := _accent(mouth, 0, duration) if result.is_empty() else float(result[0].time)
		if accent >= 0:
			if result.is_empty():
				result.append({"time":accent, "intent":"emphasis", "timing":"estimated", "emotion":emotion})
			if data.get("intent") in INTENTS:
				result[0].intent = data.intent
			result[0].gesture = data.get("gesture", "")
	var spaced: Array[Dictionary] = []
	for cue in result:
		if spaced.is_empty() or cue.time - spaced.back().time >= MIN_GAP:
			spaced.append(cue)
		elif _importance(cue) > _importance(spaced.back()):
			spaced[-1] = cue
	return spaced


func begin(data: Dictionary, mouth: Array, duration: float) -> void:
	pending = plan(data, mouth, duration)
	_prepared.clear()
	last.clear()


func advance(motion, audible: float) -> void:
	if pending.is_empty():
		return
	var cue := pending[0]
	# Decide near the stroke, against the current pose. Late render frames skip
	# expired cues rather than firing a backlog of unrelated hand movements.
	if audible < cue.time - 1.2:
		return
	if _prepared.is_empty():
		var explicit: String = cue.get("gesture", "")
		var id := explicit
		if id.is_empty():
			id = motion.choose_gesture(cue.intent, cue.emotion)
		var lead := 0.0
		if not id.is_empty() and motion.catalog.entries.has(id):
			lead = motion.gesture_lead(id, not explicit.is_empty())
		_prepared = {"id":id, "lead":lead, "explicit":not explicit.is_empty()}
	if audible < maxf(0, cue.time - _prepared.lead):
		return
	var accepted := false
	var id: String = _prepared.id
	if not id.is_empty() and audible <= cue.time + 0.18:
		accepted = motion.redirect_gesture(id) if _prepared.explicit else motion.cue_gesture(id)
	if accepted:
		_owned[id] = motion.take_number(id)
	last = {"intent":cue.intent, "target":cue.time, "started":audible, "lead":_prepared.lead,
			"clip":id, "timing":cue.timing, "accepted":accepted}
	pending.pop_front()
	_prepared.clear()


func end(motion, interrupted: bool, awaiting_segment := false) -> void:
	pending.clear()
	_prepared.clear()
	if interrupted:
		for id: String in _owned:
			if motion.take_number(id) == _owned[id]:
				motion.cancel_gesture(id)
	if not awaiting_segment:
		_owned.clear()

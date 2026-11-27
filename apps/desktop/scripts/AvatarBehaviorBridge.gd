extends RefCounted
## Presentation context shared by facial animation and the post-animation modifier.
## Only the adapter owns these defaults. Previews do not mutate this state.

const ACTIVITIES := ["idle", "conversation", "thinking", "working", "resting"]
const EMOTIONS := ["neutral", "happy", "sad", "angry", "surprised", "confused", "curious", "relaxed", "soft", "excited"]
const ATTENTION := ["user", "center", "away"]

var activity := "idle"
var emotion := "neutral"
var intensity := 0.0
var attention := "user"
var gesture_intensity := 0.0


func from_state(state: String) -> void:
	activity = "conversation" if state == "speaking" else state
	attention = "center" if activity in ["thinking", "working"] else "user"
	gesture_intensity = 0.0


func from_emotion(value: String) -> void:
	if value in EMOTIONS:
		emotion = value
		intensity = 0.0 if value == "neutral" else 0.75


func read(data: Dictionary) -> bool:
	if data.size() != 5 or not (data.get("activity") in ACTIVITIES and data.get("emotion") in EMOTIONS
			and data.get("attention") in ATTENTION):
		return false
	for key in ["intensity", "gesture_intensity"]:
		var amount: Variant = data.get(key)
		if not (amount is float or amount is int) or not is_finite(amount) or amount < 0 or amount > 1:
			return false
	activity = data.activity
	emotion = data.emotion
	intensity = data.intensity
	attention = data.attention
	gesture_intensity = data.gesture_intensity
	return true

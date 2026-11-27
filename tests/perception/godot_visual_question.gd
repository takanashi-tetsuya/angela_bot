extends SceneTree
## Exercise the shipped desktop scene and inspect its synchronized speech caption.
var main
var inspected := false
var caption := ""
var spoken_emotion := ""
var deadline := 0


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	deadline = Time.get_ticks_msec() + 150000


func _process(_delta: float) -> bool:
	if not main.is_node_ready():
		return false
	if Time.get_ticks_msec() > deadline:
		push_error("Timed out waiting for observed object to reach speech playback")
		quit(1)
		return false
	inspected = inspected or main._performance.embodied.active == "observe"
	var bubble = main.get_node("SpeechCaption")
	if bubble.visible:
		caption = bubble.text
		spoken_emotion = main.get_node("Avatar")._voice_context.get("emotion", "")
	elif not caption.is_empty():
		print("INSPECTED ", inspected)
		print("QUESTION ", caption)
		print("SPOKEN_EMOTION ", spoken_emotion)
		quit()
	return false

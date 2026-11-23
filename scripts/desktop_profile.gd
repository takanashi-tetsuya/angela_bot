extends SceneTree
## Exercise the real character and frame scheduler using wall-clock phases.
const PHASES := ["idle", "think", "work", "speak", "hidden"]
var avatar
var start := 0
var index := -1
var next_sample := 0
var duration := 0
var phase_ms := 0
var frames := 0


func _initialize() -> void:
	call_deferred("_start")


func _start() -> void:
	var main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	avatar = main.get_node("Avatar")
	duration = OS.get_environment("ANGELA_PROFILE_SECONDS").to_int() * 1000
	phase_ms = clampi(duration / PHASES.size(), 2000, 15000)
	start = Time.get_ticks_msec()
	print("DEVICE ", RenderingServer.get_video_adapter_name())


func _process(_delta: float) -> bool:
	if not avatar:
		return false
	var elapsed := Time.get_ticks_msec() - start
	var phase: int = (elapsed / phase_ms) % PHASES.size()
	if phase != index:
		index = phase
		var hidden: bool = PHASES[index] == "hidden"
		avatar.visible = not hidden
		avatar.set_action("idle" if hidden else PHASES[index])
	frames += 1
	if elapsed >= next_sample:
		print("FRAME ", JSON.stringify({"ms": elapsed, "phase": PHASES[index], "phase_ms": elapsed % phase_ms,
				"frames": frames, "limit": Engine.max_fps, "subviewport": avatar.get_node("World").render_target_update_mode}))
		next_sample = elapsed + 1000
	return elapsed >= duration

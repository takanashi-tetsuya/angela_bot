extends Node
## The desktop uses a single window. Keep its network, UI and audio children alive at all rates.

const IDLE_FPS := 12
const THINK_FPS := 15
const INTERACTION_FPS := 48
const HIDDEN_FPS := 10

@onready var avatar = get_parent()
@onready var world: SubViewport = avatar.get_node("World")
@onready var tree: AnimationTree = avatar.get_node("World/Stage/Tree")

var _interactive_until := 0
var _sleeping := false
var _headless := DisplayServer.get_name() == "headless"


func _input(event: InputEvent) -> void:
	if event is InputEventMouseMotion or event.is_pressed():
		_interactive_until = Time.get_ticks_msec() + 850


func _process(_delta: float) -> void:
	if not avatar.local_pose:
		return
	var window := get_window()
	var hidden: bool = not avatar.is_visible_in_tree()
	if not hidden and not _headless:
		hidden = window.mode == Window.MODE_MINIMIZED or not DisplayServer.window_can_draw(window.get_window_id())
	if hidden != _sleeping:
		_sleeping = hidden
		world.render_target_update_mode = SubViewport.UPDATE_DISABLED if hidden else SubViewport.UPDATE_WHEN_VISIBLE
		tree.active = not hidden
		if not hidden:
			avatar.motion.playback.start(avatar.motion.action)
		avatar.face.set_process(not hidden)
		avatar.local_pose.set_motion_active(not hidden)
		avatar.motion.set_process(not hidden)
	if hidden:
		Engine.max_fps = HIDDEN_FPS
	elif avatar.face.speaking or avatar.motion.has_gesture() or Time.get_ticks_msec() < _interactive_until:
		Engine.max_fps = INTERACTION_FPS
	elif avatar.motion.action == "think":
		Engine.max_fps = THINK_FPS
	elif avatar.motion.action == "idle":
		Engine.max_fps = IDLE_FPS
	else:
		Engine.max_fps = INTERACTION_FPS

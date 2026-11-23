extends SceneTree
## Observe the rendered skeleton after LocalPose has applied its offsets.
var avatar
var last := Vector2.INF


func _initialize() -> void:
	call_deferred("_start")


func _start() -> void:
	var main: Control = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	avatar = main.get_node("Avatar")
	avatar.local_pose.modification_processed.connect(_observe_pose)


func _observe_pose() -> void:
	var gaze: Vector2 = avatar.local_pose.gaze
	if last == Vector2.INF or last.distance_to(gaze) > 0.04:
		var head: Quaternion = avatar.model.skeleton.get_bone_pose_rotation(avatar.model.bones["head"])
		print("GAZE ", gaze.x, " ", gaze.y, " ", head.x, " ", head.y, " ", head.z, " ", head.w)
		last = gaze

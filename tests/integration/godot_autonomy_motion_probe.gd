extends SceneTree

var main
var peak := 0.0
var first := Quaternion.IDENTITY
var rig: Skeleton3D
var arm: int


func _initialize() -> void:
	main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	call_deferred("_listen")


func _listen() -> void:
	var avatar = main.get_node("Avatar")
	var rates := []
	for elapsed in [0.30, 0.60]:
		avatar.set_window_walking(true)
		avatar.confirm_window_step(Vector2(24, 0), elapsed)
		avatar.motion._process(1.0 / 60.0)
		rates.append(avatar.motion._tree.get("parameters/BaseSpeed/scale"))
		avatar.set_window_walking(false)
	print("GAIT_SPEED_RATIO ", rates[0] / rates[1])
	rig = avatar.model.skeleton
	arm = avatar.model.bones.leftUpperArm
	avatar.model.bones.erase("leftUpperArm")
	print("STRETCH_WITHOUT_ARM ", "stretch" in main._performance.actions())
	avatar.model.bones.leftUpperArm = arm
	var head: int = avatar.model.bones.head
	avatar.model.bones.erase("head")
	var supported: Array = main._performance.embodied.available()
	print("NO_HEAD_FALLBACK ", "observe" not in supported and "point_at" not in supported and "return_to_idle" in supported)
	avatar.model.bones.head = head
	var client = main.get_node("EventClient")
	client.received.connect(func(kind, data):
		if kind == "autonomy.perform" and data.action == "stretch":
			first = rig.get_bone_pose_rotation(arm))
	process_frame.connect(func():
		if main._performance.active_action == "stretch":
			peak = maxf(peak, first.angle_to(rig.get_bone_pose_rotation(arm))))
	client.availability_changed.connect(func(online):
		if not online:
			print("STRETCH_ARM_DEGREES ", rad_to_deg(peak))
			print("OFFLINE_ACTIVE ", main._performance.active_id.is_empty())
			for i in 3:
				main._on_avatar_clicked()
				print("OFFLINE_TAP ", i+1, " ", avatar.face.emotion)
			quit())

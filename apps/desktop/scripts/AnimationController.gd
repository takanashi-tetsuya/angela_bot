extends AnimationPlayer
## Retarget high-level poses in anatomical axes onto any supported humanoid rig.

const ACTIONS := ["idle", "walk", "think", "speak", "work", "remind", "confused"]
const Poses = preload("res://assets/animations/HumanoidPoses.gd")

var action := "idle"
var playback: AnimationNodeStateMachinePlayback


func setup(model, tree: AnimationTree) -> void:
	var rig: Skeleton3D = model.skeleton
	var library := AnimationLibrary.new()
	var machine := AnimationNodeStateMachine.new()
	var rig_path := get_node(root_node).get_path_to(rig)
	for name in ACTIONS:
		var spec: Array = Poses.SERIES[name]
		var clip := Animation.new()
		clip.length = spec[0]
		clip.loop_mode = Animation.LOOP_LINEAR
		for role in model.bones:
			var index: int = model.bones[role]
			var track := clip.add_track(Animation.TYPE_ROTATION_3D)
			clip.track_set_path(track, NodePath("%s:%s" % [rig_path, rig.get_bone_name(index)]))
			var first := _rotation(rig, index, role, spec[1].get(role, Vector3.ZERO))
			var second := _rotation(rig, index, role, spec[2].get(role, Vector3.ZERO))
			clip.rotation_track_insert_key(track, 0.0, first)
			clip.rotation_track_insert_key(track, clip.length / 2.0, second)
			clip.rotation_track_insert_key(track, clip.length, first)
		library.add_animation(name, clip)
		var node := AnimationNodeAnimation.new()
		node.animation = name
		machine.add_node(name, node)
	for left in ACTIONS:
		for right in ACTIONS:
			if left != right:
				var crossfade := AnimationNodeStateMachineTransition.new()
				crossfade.xfade_time = 0.18
				machine.add_transition(left, right, crossfade)
	add_animation_library("", library)
	tree.tree_root = machine
	tree.active = true
	playback = tree.get("parameters/playback")
	playback.start("idle")


func _rotation(rig: Skeleton3D, index: int, role: String, offset: Vector3) -> Quaternion:
	# VRM humanoids rest in a T-pose. Bring upper arms to the sides in the
	# skeleton's coordinate frame, even if a model has nonstandard bone roll.
	if role == "leftUpperArm":
		offset.z -= 68
	elif role == "rightUpperArm":
		offset.z += 68
	var rest := rig.get_bone_rest(index).basis.get_rotation_quaternion()
	var axes := rig.get_bone_global_rest(index).basis.get_rotation_quaternion()
	var rotation := Quaternion.from_euler(offset * PI / 180.0)
	return (rest * axes.inverse() * rotation * axes).normalized()


func set_action(value: String) -> void:
	if playback and value in ACTIONS and action != value:
		action = value
		playback.travel(value)

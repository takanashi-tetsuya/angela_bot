extends SceneTree
## The first fixture is a valid character. Every following fixture must select the public model.

func _initialize() -> void:
	call_deferred("_exercise")


func _exercise() -> void:
	var paths := OS.get_cmdline_user_args()
	for i in paths.size():
		OS.set_environment("ANGELA_AVATAR_PATH", paths[i])
		var avatar = load("res://scenes/Avatar.tscn").instantiate()
		root.add_child(avatar)
		var expected: String = paths[i] if i == 0 else avatar.PLACEHOLDER
		if avatar.model_path != expected or avatar.motion.playback == null:
			push_error("Unexpected avatar selection for %s" % paths[i].get_file())
			quit(1)
			return
		avatar.free()
	print("Avatar attachment checks passed")
	quit()

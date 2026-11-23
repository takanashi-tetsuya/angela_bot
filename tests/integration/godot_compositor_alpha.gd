extends SceneTree
## Check the compositor's PNG instead of a readback of Godot's inner viewport.

func _initialize() -> void:
	var image := Image.load_from_file(OS.get_cmdline_user_args()[0])
	if image != null:
		var bounds := image.get_used_rect()
		var extent := image.get_size()
		# A visible avatar surrounded by transparency on every side at 125% DPI.
		if (extent == Vector2i(438, 625) and bounds.size.x > 32 and bounds.size.y > 32
				and bounds.position.x > 0 and bounds.position.y > 0
				and bounds.end.x < extent.x and bounds.end.y < extent.y):
			print("ANGELA_ALPHA_OK ", bounds)
			quit()
			return
		push_error("In a %s capture, nontransparent pixels occupy %s" % [extent, bounds])
	quit(1)

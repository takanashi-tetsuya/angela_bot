extends SceneTree
## Sample the rendered avatar and transparent window inside the private compositor.

func _initialize() -> void:
	call_deferred("_measure")


func _measure() -> void:
	var main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	for frame in 24:
		await RenderingServer.frame_post_draw
	var view: SubViewport = main.get_node("Avatar/World")
	var avatar := view.get_texture().get_image()
	var opaque := 0
	for y in range(0, avatar.get_height(), 4):
		for x in range(0, avatar.get_width(), 4):
			if avatar.get_pixel(x, y).a > 0.9:
				opaque += 1
	var scales := []
	for screen in DisplayServer.get_screen_count():
		scales.append(DisplayServer.screen_get_scale(screen))
	print("ANGELA_FRAME ", JSON.stringify({
		"backend": DisplayServer.get_name(),
		"screens": scales,
		"placeholder": main.get_node("Avatar").model_path,
		"transparent": root.transparent,
		"borderless": root.borderless,
		"window_corner_alpha": root.get_texture().get_image().get_pixel(0, 0).a,
		"avatar_corner_alpha": avatar.get_pixel(0, 0).a,
		"opaque_samples": opaque,
	}))
	quit()

extends SceneTree
## Sample the rendered avatar and transparent window inside the private compositor.

func _initialize() -> void:
	call_deferred("_measure")


func _measure() -> void:
	var main = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	for frame in 24:
		await RenderingServer.frame_post_draw
	var window_image := root.get_texture().get_image()
	# Probe where the composer and voice controls would be painted if the panel were open.
	for y in range(3 * window_image.get_height() / 4, window_image.get_height(), 4):
		for x in range(0, window_image.get_width(), 4):
			if window_image.get_pixel(x, y).a > 0:
				push_error("The closed chat panel still paints into the transparent window.")
				quit(1)
				return
	var view: SubViewport = main.get_node("Avatar/World")
	var avatar := view.get_texture().get_image()
	var control: Control = main.get_node("Avatar")
	var displayed_pixels := control.size * control.get_viewport_transform().get_scale()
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
		"avatar_drawable_size": [displayed_pixels.x, displayed_pixels.y],
		"avatar_render_size": [avatar.get_width(), avatar.get_height()],
		"avatar_msaa": view.msaa_3d,
		"transparent": root.transparent,
		"borderless": root.borderless,
		"window_corner_alpha": window_image.get_pixel(0, 0).a,
		"avatar_corner_alpha": avatar.get_pixel(0, 0).a,
		"opaque_samples": opaque,
	}))
	# The inspector shares the final surface with the pet. Closing it must
	# remove the drawn pixels used by the compositor's input-region mask.
	var panel: Control = main.get_node("MotionDebugPanel")
	var center := Vector2i(panel.get_global_rect().get_center() * Vector2(window_image.get_size()) / main.size)
	panel.show()
	for frame in 3:
		await RenderingServer.frame_post_draw
	if root.get_texture().get_image().get_pixelv(center).a < 0.9:
		push_error("Motion inspector is missing from the composed Wayland frame")
		quit(1)
		return
	panel.hide()
	for frame in 3:
		await RenderingServer.frame_post_draw
	if root.get_texture().get_image().get_pixelv(center).a != 0.0:
		push_error("Motion inspector left an opaque input region after closing")
		quit(1)
		return
	quit()

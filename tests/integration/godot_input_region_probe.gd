extends SceneTree
## Observe real controls; all clicks come from the private Wayland compositor.

func _initialize() -> void:
	call_deferred("_observe")


func _receive(event: InputEvent) -> void:
	if event is InputEventMouseButton and event.button_index == MOUSE_BUTTON_LEFT and event.pressed:
		print("RECEIVER_CLICK")


func _observe() -> void:
	if "--receiver" in OS.get_cmdline_user_args():
		var target := ColorRect.new()
		target.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
		target.gui_input.connect(_receive)
		root.add_child(target)
		await RenderingServer.frame_post_draw
		print("RECEIVER_READY")
		return

	var main: Control = load("res://scenes/Main.tscn").instantiate()
	root.add_child(main)
	var bubble: Control = main.get_node("ChatBubble")
	var composer: LineEdit = bubble.get_node("Layout/Composer/Input")
	var close_button: Button = bubble.get_node("Layout/Header/Close")
	bubble.visibility_changed.connect(func():
		if bubble.visible:
			_report_controls.call_deferred(main, bubble, composer, close_button)
		else:
			print("CHAT_CLOSED"))
	composer.gui_input.connect(func(event):
		if event is InputEventMouseButton and event.button_index == MOUSE_BUTTON_LEFT and event.pressed:
			print("COMPOSER_CLICK"))
	for frame in 8:
		await RenderingServer.frame_post_draw
	var img := root.get_texture().get_image()
	var solid := _sample(img, true)
	var gap := _sample(img, false)
	print("TARGETS ", JSON.stringify({
		"solid": solid, "gap": gap, "bottom": [0.5, 0.88],
		"texture": [img.get_width(), img.get_height()]}))


func _report_controls(main: Control, bubble: Control, composer: LineEdit, close_button: Button) -> void:
	for frame in 3:
		await RenderingServer.frame_post_draw
	# The rounded panel's corner is inside its bounds but contains no painted pixel.
	var corner := (bubble.get_global_rect().position + Vector2(2, 2)) / main.size
	var image := root.get_texture().get_image()
	var sample := Vector2i(corner * Vector2(image.get_size()))
	if image.get_pixelv(sample).a != 0.0:
		push_error("Expected transparent pixels inside the rounded panel corner")
		quit(1)
		return
	print("CONTROLS ", JSON.stringify({
		"composer": _center(composer, main.size), "close": _center(close_button, main.size),
		"corner": [corner.x, corner.y]}))


func _center(control: Control, viewport_size: Vector2) -> Array:
	var point := control.get_global_rect().get_center() / viewport_size
	return [point.x, point.y]


func _sample(img: Image, solid: bool) -> Array:
	# Start near the torso, within the avatar's interaction area. Require a stable
	# neighborhood so incidental movement or 1-pixel rounding cannot flip the result.
	var w := img.get_width()
	var h := img.get_height()
	var offsets := [-5, 0, 5]
	for y in range(int(h * 0.29), int(h * 0.50), 3):
		for x in range(int(w * 0.27), int(w * 0.74), 3):
			var match_count := 0
			for dx in offsets:
				for dy in offsets:
					var alpha := img.get_pixel(x + dx, y + dy).a
					if (alpha > 0.98 if solid else alpha == 0.0):
						match_count += 1
			if match_count == 9:
				return [float(x) / w, float(y) / h]
	push_error("Missing visible character or transparent gap")
	quit(1)
	return []

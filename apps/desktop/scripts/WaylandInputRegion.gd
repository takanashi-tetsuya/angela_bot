extends Node
## Publish the alpha of the final composited frame, including embedded dialogs and menus.

const NATIVE := &"AngelaWaylandInput"
var _window: Window
@onready var caption = $"../SpeechCaption"


func _enter_tree() -> void:
	if DisplayServer.get_name().to_lower() != "wayland":
		return
	if not ClassDB.class_exists(NATIVE):
		if OS.get_environment("ANGELA_WAYLAND_INPUT_REQUIRED") == "1":
			push_error("The Wayland desktop requires its native input region extension.")
			get_tree().quit(1)
		return
	_window = get_window()
	# A newly created surface has an unrestricted input region until its first frame.
	if not _publish(PackedByteArray(), Vector2i.ZERO):
		return
	RenderingServer.frame_post_draw.connect(_after_draw)


func _exit_tree() -> void:
	if RenderingServer.frame_post_draw.is_connected(_after_draw):
		RenderingServer.frame_post_draw.disconnect(_after_draw)


func _after_draw() -> void:
	if not _window.visible:
		return
	var image := _window.get_texture().get_image()
	if image == null or image.is_empty() or image.get_size() != _window.size:
		# A DPI transition can change the Wayland destination before the next full
		# framebuffer arrives. Do not hit-test the previous buffer at the new scale.
		_publish(PackedByteArray(), Vector2i.ZERO)
		return
	if image.get_format() != Image.FORMAT_RGBA8:
		image.convert(Image.FORMAT_RGBA8)
	caption.restore_input_pixels(image)
	if not _publish(image.get_data(), image.get_size()):
		RenderingServer.frame_post_draw.disconnect(_after_draw)


func _publish(rgba: PackedByteArray, pixels: Vector2i) -> bool:
	# On Wayland this overload returns the main surface's fractional scale. Supplying
	# a screen index would return wl_output's rounded integer scale instead.
	var logical := Vector2i((Vector2(_window.size) / DisplayServer.screen_get_scale()).round()).max(Vector2i.ONE)
	if ClassDB.class_call_static(NATIVE, &"apply_frame", rgba, pixels.x, pixels.y, logical.x, logical.y):
		return true
	push_error("Could not install the desktop pet's Wayland input region.")
	get_tree().quit(1)
	return false

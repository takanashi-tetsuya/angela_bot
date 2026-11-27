extends Label
## A caption for the PCM segment reaching the speakers. It never opens the chat.

const COLLAPSED_STATUS_HEIGHT := 30.0
@onready var avatar: TextureRect = $"../Avatar"
@onready var chat: Control = $"../ChatBubble"
@onready var dock: Container = $"../StatusDock"
@onready var debug_panel: Control = $"../MotionDebugPanel"


func _ready() -> void:
	chat.visibility_changed.connect(_place)
	debug_panel.visibility_changed.connect(_place)
	dock.sort_children.connect(_place)
	get_parent().resized.connect(_place)
	minimum_size_changed.connect(_place)


func display(spoken: String) -> void:
	text = spoken.strip_edges()
	_place()


func _place() -> void:
	visible = not text.is_empty() and not debug_panel.visible
	if not visible:
		return
	var viewport_size: Vector2 = get_parent().size
	var inset := get_theme_stylebox("normal").get_minimum_size()
	var font := get_theme_font("font")
	var unwrapped := font.get_string_size(text, HORIZONTAL_ALIGNMENT_LEFT, -1, get_theme_font_size("font_size")).x
	size = Vector2(minf(ceilf(unwrapped + inset.x + 1), viewport_size.x - 24), 0)
	var dock_edge := dock.get_global_rect().position.y + COLLAPSED_STATUS_HEIGHT
	for item in dock.get_children():
		if item is Control and item.visible:
			dock_edge = maxf(dock_edge, item.get_global_rect().end.y)
	var top := avatar.get_global_rect().end.y - size.y - 6 if chat.visible else dock_edge + 6
	position = Vector2(roundf((viewport_size.x - size.x) / 2), maxf(0, minf(top, viewport_size.y - size.y - 2)))


## Remove display-only pixels from the compositor hit mask. With the chat open
## the balloon sits over the lower avatar, whose silhouette must still be draggable.
func restore_input_pixels(frame: Image) -> void:
	if not visible or not get_window().get_embedded_subwindows().is_empty():
		return
	var to_pixels := get_viewport().get_final_transform()
	var rect := Rect2i(to_pixels * get_global_rect()).intersection(Rect2i(Vector2i.ZERO, frame.get_size()))
	if not rect.has_area():
		return
	if chat.visible:
		var avatar_pixels := Rect2i(to_pixels * avatar.get_global_rect())
		var texture_image := avatar.texture.get_image()
		if texture_image == null or texture_image.is_empty():
			return
		var overlap := rect.intersection(avatar_pixels)
		if overlap.has_area():
			var ratio := Vector2(texture_image.get_size()) / Vector2(avatar_pixels.size)
			var source := Rect2i(Vector2(overlap.position - avatar_pixels.position) * ratio, Vector2(overlap.size) * ratio)
			var patch := texture_image.get_region(source)
			patch.resize(overlap.size.x, overlap.size.y, Image.INTERPOLATE_BILINEAR)
			patch.convert(frame.get_format())
			frame.blit_rect(patch, Rect2i(Vector2i.ZERO, patch.get_size()), overlap.position)
	else:
		# This area is below the avatar and any visible desktop controls.
		frame.fill_rect(rect, Color.TRANSPARENT)

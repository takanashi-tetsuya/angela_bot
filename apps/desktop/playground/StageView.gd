extends Control
## Camera and floor belong to the viewer. The production Avatar owns the rig and playback.

signal camera_adjusted

@onready var avatar = $Avatar
@onready var camera: Camera3D = $Avatar/World/Camera
var _box: AABB
var _floor_grid: MeshInstance3D
var _desktop_size: Vector2
var _desktop_camera: Transform3D
var _desktop_height: float
var _target := Vector3.ZERO
var _yaw := 0.0
var _pitch := 0.0
var _zoom := 1.0
var _desktop_frame := false
var _show_grid := true


func _ready() -> void:
	var governor := avatar.get_node("FrameRate")
	governor.set_process(false)
	governor.set_process_input(false)
	Engine.max_fps = 60
	if not avatar.model or not avatar.model.scene:
		return
	# Avatar has already framed the model in its desktop-sized rectangle.
	_desktop_size = avatar.size
	_desktop_camera = camera.transform
	_desktop_height = camera.size
	_box = avatar.model.bounds(avatar.get_node("World/Stage"))
	_make_floor()
	resized.connect(_fit)
	show_view("front")


func show_view(preset: String) -> void:
	_desktop_frame = preset == "desktop"
	_yaw = {"side": PI * 0.5, "back": PI}.get(preset, 0.0)
	_pitch = 0.0 if _desktop_frame else deg_to_rad(5.0)
	_zoom = 1.0 if _desktop_frame else 1.06
	_target = _box.get_center()
	if preset == "portrait":
		_target.y += _box.size.y * 0.22
		_zoom = 0.54
	_fit()


func set_floor_visible(enabled: bool) -> void:
	_show_grid = enabled
	if _floor_grid:
		_floor_grid.visible = enabled and not _desktop_frame


func _fit() -> void:
	if not _floor_grid:
		return
	var frame := size
	if _desktop_frame:
		frame = _desktop_size * minf(size.x / _desktop_size.x, size.y / _desktop_size.y)
	avatar.size = frame
	avatar.position = (size - frame) * 0.5
	_floor_grid.visible = _show_grid and not _desktop_frame
	_pose_camera()


func _pose_camera() -> void:
	if _desktop_frame:
		camera.transform = _desktop_camera
		camera.size = _desktop_height
		return
	var aspect := maxf(avatar.size.x, 1.0) / maxf(avatar.size.y, 1.0)
	var pet_extent := maxf(_box.size.y, _box.size.x / _desktop_size.aspect())
	camera.size = _desktop_height * _zoom * maxf(_box.size.y, _box.size.x / aspect) / maxf(pet_extent, 0.001)
	var orbit := Vector3(sin(_yaw) * cos(_pitch), sin(_pitch), cos(_yaw) * cos(_pitch))
	camera.position = _target + orbit * _desktop_camera.origin.distance_to(_box.get_center())
	camera.look_at(_target, Vector3.UP)


func _gui_input(event: InputEvent) -> void:
	if not _floor_grid:
		return
	if event is InputEventMouseMotion:
		if event.button_mask & MOUSE_BUTTON_MASK_LEFT:
			_yaw -= event.relative.x * 0.009
			_pitch = clampf(_pitch + event.relative.y * 0.008, -1.25, 1.25)
		elif event.button_mask & MOUSE_BUTTON_MASK_MIDDLE:
			var units := camera.size / maxf(avatar.size.y, 1.0)
			_target += (-camera.basis.x * event.relative.x + camera.basis.y * event.relative.y) * units
		else:
			return
	elif event is InputEventMouseButton and event.pressed:
		match event.button_index:
			MOUSE_BUTTON_WHEEL_UP: _zoom = maxf(_zoom / 1.12, 0.18)
			MOUSE_BUTTON_WHEEL_DOWN: _zoom = minf(_zoom * 1.12, 3.5)
			_: return
	else:
		return
	if _desktop_frame:
		_desktop_frame = false
		_fit()
	else:
		_pose_camera()
	camera_adjusted.emit()
	accept_event()


func _make_floor() -> void:
	var material := StandardMaterial3D.new()
	material.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
	material.albedo_color = Color("#445563")
	var grid := ImmediateMesh.new()
	var step := maxf(_box.size.y * 0.14, 0.01)
	var center := _box.get_center()
	grid.surface_begin(Mesh.PRIMITIVE_LINES, material)
	for i in range(-6, 7):
		grid.surface_add_vertex(Vector3(i * step, 0, -6 * step))
		grid.surface_add_vertex(Vector3(i * step, 0, 6 * step))
		grid.surface_add_vertex(Vector3(-6 * step, 0, i * step))
		grid.surface_add_vertex(Vector3(6 * step, 0, i * step))
	grid.surface_end()
	_floor_grid = MeshInstance3D.new()
	_floor_grid.mesh = grid
	avatar.get_node("World").add_child(_floor_grid)
	_floor_grid.position = Vector3(center.x, _box.position.y - step * 0.02, center.z)

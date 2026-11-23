extends Control
## Draw only the skeletal positions captured after the production modifiers.
var diagnostics
var selected := "head"


func _draw() -> void:
	if not diagnostics or diagnostics.positions.is_empty():
		return
	var avatar = diagnostics.avatar
	var camera: Camera3D = avatar.get_node("World/Camera")
	var scale_factor: Vector2 = avatar.size / Vector2(avatar.get_node("World").size)
	var points := {}
	for role: String in diagnostics.positions:
		var p: Vector3 = diagnostics.positions[role]
		if not camera.is_position_behind(p):
			points[diagnostics.indices[role]] = avatar.position + camera.unproject_position(p) * scale_factor
	for role: String in diagnostics.indices:
		var bone: int = diagnostics.indices[role]
		if not points.has(bone):
			continue
		var parent: int = diagnostics.rig.get_bone_parent(bone)
		while parent >= 0 and not points.has(parent):
			parent = diagnostics.rig.get_bone_parent(parent)
		if parent >= 0:
			draw_line(points[parent],points[bone],Color(0.31,0.90,0.82,0.80),1.5,true)
		draw_circle(points[bone],2.4,Color(0.95,0.95,0.86))
	if diagnostics.indices.has(selected) and points.has(diagnostics.indices[selected]):
		var point: Vector2 = points[diagnostics.indices[selected]]
		draw_circle(point,4,Color.GOLD)
		draw_string(ThemeDB.fallback_font,point+Vector2(6,-5),selected,HORIZONTAL_ALIGNMENT_LEFT,-1,13,Color.GOLD)
	var proc: Dictionary = avatar.local_pose.debug_state()
	var target: Vector3 = proc.get("ik",{}).get("arm_target",Vector3.INF)
	if target.is_finite():
		_draw_target(target,camera,scale_factor,Color.ORCHID)
	for foot in proc.get("contacts",{}):
		var anchor: Vector3 = proc.contacts[foot].get("anchor",Vector3.INF)
		if anchor.is_finite():
			_draw_target(anchor,camera,scale_factor,Color.AQUAMARINE)


func _draw_target(local_point: Vector3, camera: Camera3D, scale_factor: Vector2, color: Color) -> void:
	var world: Vector3 = diagnostics.rig.to_global(local_point)
	if camera.is_position_behind(world):
		return
	var point: Vector2 = diagnostics.avatar.position + camera.unproject_position(world) * scale_factor
	draw_line(point-Vector2(5,0),point+Vector2(5,0),color,2)
	draw_line(point-Vector2(0,5),point+Vector2(0,5),color,2)

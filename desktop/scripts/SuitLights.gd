extends RefCounted
## Animate only explicitly named indicator surfaces. Keep source textures and materials intact.

var lights: Array[BaseMaterial3D] = []
var _colors: Array[Color] = []
var _last_level := -1.0
var pmx_materials


func _init(meshes: Array[MeshInstance3D], appearance = null) -> void:
	pmx_materials = appearance
	for mesh in meshes:
		for surface in mesh.mesh.get_surface_count():
			var source := mesh.get_active_material(surface) as BaseMaterial3D
			if not source or source.resource_name.to_lower() not in ["suit accents", "signal", "lamp"]:
				continue
			var lamp := source.duplicate() as BaseMaterial3D
			mesh.set_surface_override_material(surface, lamp)
			lights.append(lamp)
			_colors.append(lamp.albedo_color)


func has_indicators() -> bool:
	return not lights.is_empty() or (pmx_materials != null and pmx_materials.controls.has(pmx_materials.LIGHT))


func update(clock: float, deployed: float) -> void:
	# Tint only the authored lamp pixels, including unlit VRM materials.
	var level := deployed * (0.5 + 0.5 * sin(clock * 5.5))
	if absf(level - _last_level) < 0.015:
		return
	_last_level = level
	if pmx_materials:
		pmx_materials.set_automatic_light(level)
	for i in lights.size():
		var c := _colors[i]
		lights[i].albedo_color = Color(c.r, c.g * (1.0 - 0.23 * level), c.b * (1.0 - 0.43 * level), c.a)

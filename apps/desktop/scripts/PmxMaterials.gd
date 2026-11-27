extends RefCounted
## Instance-local PMX material morphs; the automatic suit cue yields to a manual weight.
const Surface = preload("res://shaders/pmx_surface.gdshader")
const Edge = preload("res://shaders/pmx_edge.gdshader")
const Halo = preload("res://shaders/pmx_halo.gdshader")
const LIGHT := "発光_AL用"
const LINE := "/線幅"
const SKIN := "/肌のつや"
var surfaces: Array[ShaderMaterial] = []
var controls := {}
var _manual := {}
var _automatic_light := 0.0
var _textures := {}
var _shaders := {}


func _texture(path: String) -> ImageTexture:
	if not _textures.has(path):
		var image := Image.new()
		var extension := path.get_extension().to_lower()
		var file := FileAccess.open(path, FileAccess.READ)
		if file == null:
			push_warning("Missing Angela texture: " + path.get_file())
			return null
		var content := file.get_buffer(file.get_length())
		var error := image.load_bmp_from_buffer(content) if extension == "sph" else image.load_tga_from_buffer(content)
		if error != OK or image.is_empty():
			push_error("Could not read Angela texture: " + path.get_file())
			return null
		image.generate_mipmaps()
		_textures[path] = ImageTexture.create_from_image(image)
	return _textures[path]


func add_surface(folder: String, textures: Array[String], label: String, tint: Color,
		spec: Color, power: float, flags: int, ink: Color, width: float, base: int, sphere: int) -> bool:
	var mat := ShaderMaterial.new()
	var translucent := tint.a < 0.999
	var key := Vector2i(int(translucent), flags & 1)
	if not _shaders.has(key):
		var shader := Shader.new()
		var code := Surface.code
		if translucent:
			code = code.replace("// TRANSPARENCY", "ALPHA = pixel.a;")
		if not (flags & 1):
			code = code.replace("cull_disabled", "cull_back")
		shader.code = code
		_shaders[key] = shader
	mat.shader = _shaders[key]
	mat.resource_name = label
	mat.set_shader_parameter("tint", tint)
	mat.set_shader_parameter("highlight", Vector3(spec.r, spec.g, spec.b))
	mat.set_shader_parameter("shininess", power)
	for pair in [[base, "albedo_map"], [sphere, "sphere_map"]]:
		if pair[0] >= 0:
			var tex := _texture(folder.path_join(textures[pair[0]]))
			if tex == null:
				return false
			mat.set_shader_parameter(pair[1], tex)
	if flags & 16:
		var outline := ShaderMaterial.new()
		outline.shader = Edge
		outline.set_shader_parameter("ink", ink)
		outline.set_shader_parameter("edge_width", width * 0.0003)
		mat.next_pass = outline
	surfaces.append(mat)
	return true


func bind_morph(name: String, material: int, factors: PackedFloat32Array) -> void:
	var mat := surfaces[material]
	var binding := {"mat": mat}
	if name == LIGHT:
		# The original AL morph encodes the lamp in the material's specular power.
		if float(mat.get_shader_parameter("shininess")) * factors[7] < 100.0:
			return
		var halo := ShaderMaterial.new()
		halo.shader = Halo
		halo.set_shader_parameter("paint", mat.get_shader_parameter("albedo_map"))
		if mat.next_pass:
			mat.next_pass.next_pass = halo
		else:
			mat.next_pass = halo
		binding["halo"] = halo
	elif name == LINE:
		if mat.next_pass == null:
			return
		binding["edge"] = mat.next_pass
		binding["original"] = mat.next_pass.get_shader_parameter("edge_width")
		binding["factor"] = factors[15]
	controls.get_or_add(name, []).append(binding)


func has_override(name: String) -> bool:
	return _manual.has(name)


func weight(name: String) -> float:
	return _manual.get(name, _automatic_light if name == LIGHT else 0.0)


func _apply(name: String) -> void:
	var value := weight(name)
	for binding in controls.get(name, []):
		match name:
			LIGHT:
				binding.mat.set_shader_parameter("lamp", value)
				binding.halo.set_shader_parameter("lamp", value)
			LINE:
				binding.edge.set_shader_parameter("edge_width", binding.original * lerpf(1.0, binding.factor, value))
			SKIN:
				binding.mat.set_shader_parameter("skin_matte", value)


func set_override(name: String, value: float) -> void:
	if not controls.has(name) or not is_finite(value):
		return
	if value < 0.0:
		_manual.erase(name)
	else:
		_manual[name] = clampf(value, 0.0, 1.0)
	_apply(name)


func set_automatic_light(value: float) -> void:
	_automatic_light = value
	if not _manual.has(LIGHT):
		_apply(LIGHT)

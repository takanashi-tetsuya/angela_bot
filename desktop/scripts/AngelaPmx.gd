extends RefCounted
## Runtime adapter for the Windows100% Angela model. All model data stays in its original folder.
## The fingerprint identifies the PMX 2.0 layout and rig for this character-specific profile.
const SOURCE_SHA256 := "e391d78631ee1bf2dce8417318896f977a06a07a44d0ddd74db7f8bc0ea1c7a9"
const UNIT := 0.08
const Materials = preload("res://scripts/PmxMaterials.gd")
const EXPRESSION := {
	"blink": {"まばたき": 1.0}, "blinkLeft": {"ウィンク右": 1.0}, "blinkRight": {"ウィンク": 1.0},
	"aa": {"あ": 1.0}, "ih": {"い": 1.0}, "ou": {"う": 1.0}, "ee": {"え": 1.0}, "oh": {"お": 1.0},
	"happy": {"にこ": 0.85, "にこり": 0.75}, "sad": {"困る": 0.9, "たれ目": 0.55},
	"angry": {"怒り": 1.0, "じと目": 0.45}, "surprised": {"びっくり": 1.0, "上": 0.65},
	"relaxed": {"なごみ": 0.65, "にこ": 0.25}, "soft": {"にこり": 0.5, "たれ目": 0.22},
	"curious": {"上": 0.65, "にやり": 0.22}, "confused": {"困る": 0.9, "じと目": 0.25},
	"excited": {"にこ": 0.95, "びっくり": 0.52, "ほお赤": 0.4},
}
var _data: PackedByteArray
var _at := 17 # After the PMX header and its eight settings.
var _position := PackedVector3Array()
var _normal := PackedVector3Array()
var _uv := PackedVector2Array()
var _bones := PackedInt32Array()
var _weights := PackedFloat32Array()
var _faces := PackedInt32Array()
var _surface_counts: Array[int] = []
var _morphs := {}
var _affected := {}
var _joint_ids := {}


func _int() -> int:
	_at += 4
	return _data.decode_s32(_at - 4)


func _float() -> float:
	_at += 4
	return _data.decode_float(_at - 4)


func _vec3() -> Vector3:
	return Vector3(_float(), _float(), -_float())


func _text() -> String:
	var length := _int()
	_at += length
	return _data.slice(_at - length, _at).get_string_from_utf16()


func _read_vertices() -> void:
	var count := _int()
	_position.resize(count)
	_normal.resize(count)
	_uv.resize(count)
	_bones.resize(count * 4)
	_weights.resize(count * 4)
	for i in count:
		_position[i] = _vec3() * UNIT
		_normal[i] = _vec3()
		_uv[i] = Vector2(_float(), _float())
		var kind := _data[_at]
		_at += 1
		_bones[i * 4] = _data.decode_s16(_at)
		_at += 2
		if kind == 0: # BDEF1
			_weights[i * 4] = 1.0
		else:
			# BDEF2 and SDEF retain both influences under Godot's linear skinning.
			_bones[i * 4 + 1] = _data.decode_s16(_at)
			_at += 2
			var w := _float()
			_weights[i * 4] = w
			_weights[i * 4 + 1] = 1.0 - w
			if kind == 3:
				_at += 36
		_at += 4 # Per-vertex outline scale.
	var bytes := _int() * 4
	_faces = _data.slice(_at, _at + bytes).to_int32_array()
	_at += bytes


func _read_materials(folder: String, appearance) -> bool:
	var textures: Array[String] = []
	for i in _int():
		textures.append(_text())
	for i in _int():
		var name := _text()
		_text()
		var diffuse := Color(_float(), _float(), _float(), _float())
		var spec := Color(_float(), _float(), _float())
		var power := _float()
		_at += 12
		var flags := _data[_at]
		_at += 1
		var edge := Color(_float(), _float(), _float(), _float())
		var width := _float()
		var base := _data.decode_s8(_at)
		var sphere := _data.decode_s8(_at + 1)
		var sphere_mode := _data[_at + 2]
		_at += 5 # Shared and custom toon indices are both one byte in this PMX.
		_text()
		_surface_counts.append(_int())
		if not appearance.add_surface(folder, textures, name, diffuse, spec, power, flags, edge, width,
				base, sphere if sphere_mode == 1 else -1):
			return false
	return true


func _read_rig(model) -> void:
	var rig := Skeleton3D.new()
	rig.name = "Skeleton3D"
	var locations: Array[Vector3] = []
	var parents: Array[int] = []
	for i in _int():
		var name := _text()
		_text()
		_joint_ids[name] = i
		rig.add_bone(name)
		locations.append(_vec3() * UNIT)
		parents.append(_data.decode_s16(_at))
		var flags := _data.decode_u16(_at + 6)
		_at += 8
		_at += 2 if flags & 1 else 12
		if flags & 0x300:
			_at += 6
		if flags & 0x400:
			_at += 12
		if flags & 0x800:
			_at += 24
		if flags & 0x2000:
			_at += 4
		if flags & 0x20:
			_at += 10
			for link in _int():
				var limited := _data[_at + 2]
				_at += 3 + 24 * limited
	# MMD upper and lower body controls are siblings. The desktop pelvis drives both.
	parents[_joint_ids["上半身"]] = _joint_ids["下半身"]
	for i in locations.size():
		var parent := parents[i]
		rig.set_bone_parent(i, parent)
		var offset := locations[i] if parent < 0 else locations[i] - locations[parent]
		rig.set_bone_rest(i, Transform3D(Basis.IDENTITY, offset))
	rig.reset_bone_poses()
	model.scene = Node3D.new()
	model.scene.name = "Angela"
	model.scene.add_child(rig)
	model.skeleton = rig
	var roles := {"hips": "下半身", "spine": "上半身", "chest": "上半身2", "neck": "首", "head": "頭"}
	var limbs := {"Eye": "目", "Shoulder": "肩", "UpperArm": "腕", "LowerArm": "ひじ", "Hand": "手首",
			"UpperLeg": "足", "LowerLeg": "ひざ", "Foot": "足首"}
	var digits := {"Thumb": "親指", "Index": "人指", "Middle": "中指", "Ring": "薬指", "Little": "小指"}
	for side: String in ["left", "right"]:
		var jp := "左" if side == "left" else "右"
		for role in limbs:
			roles[side + role] = jp + limbs[role]
		for digit in digits:
			var joints := ["Metacarpal", "Proximal", "Distal"] if digit == "Thumb" else ["Proximal", "Intermediate", "Distal"]
			for j in 3:
				var number := j if digit == "Thumb" else j + 1
				model.finger_bones[side + digit + joints[j]] = _joint_ids[jp + digits[digit] + "０１２３"[number]]
		# Motion packs use a T-pose reference. Undo the PMX's arm slope in world axes.
		var direction: Vector3 = locations[_joint_ids[jp + "ひじ"]] - locations[_joint_ids[jp + "腕"]]
		var horizontal := Vector3.RIGHT if side == "left" else Vector3.LEFT
		model.motion_reference[side + "UpperArm"] = Quaternion(direction.normalized(), horizontal)
		for strand in 4:
			var chain: Array = []
			for j in 17:
				var bone: int = _joint_ids[jp + "おさげ_%d_%d" % [j, strand]]
				chain.append({"bone": bone, "drag": 0.62, "stiffness": 1.0, "gravity": 0.0, "direction": Vector3.DOWN})
				model.spring_bones[bone] = true
			model.spring_chains.append(chain)
	for role in roles:
		model.bones[role] = _joint_ids[roles[role]]
	for name in ["右髪", "左髪", "右横髪１", "左横髪１", "前髪２"]:
		model.hair.append(_joint_ids[name])
	model.garment_bones.append(_joint_ids["ｽｶｰﾄ"])


func _read_morphs(appearance) -> void:
	for i in _int():
		var name := _text()
		_text()
		var kind := _data[_at + 1]
		_at += 2
		var count := _int()
		if kind == 1:
			var offsets := {}
			for j in count:
				var vertex := _int()
				offsets[vertex] = _vec3() * UNIT
				_affected[vertex] = true
			_morphs[name] = offsets
		else:
			# Multiply-material offsets, retained as the source's three independent controls.
			for j in count:
				var mat := _data.decode_s8(_at)
				_at += 2
				var factors := _data.slice(_at, _at + 112).to_float32_array()
				_at += 112
				appearance.bind_morph(name, mat, factors)


func _add_geometry(model, appearance) -> void:
	var body := ArrayMesh.new()
	var face := ArrayMesh.new()
	face.blend_shape_mode = Mesh.BLEND_SHAPE_MODE_NORMALIZED
	for name in _morphs:
		face.add_blend_shape(name)
	var start := 0
	for surface in _surface_counts.size():
		var elements := _faces.slice(start, start + _surface_counts[surface])
		start += elements.size()
		var local := {}
		var vertices := PackedInt32Array()
		var has_morph := false
		for j in elements.size():
			var id := elements[j]
			if not local.has(id):
				local[id] = vertices.size()
				vertices.append(id)
				has_morph = has_morph or _affected.has(id)
			elements[j] = local[id]
		var pos := PackedVector3Array()
		var norm := PackedVector3Array()
		var uv := PackedVector2Array()
		var bones := PackedInt32Array()
		var weights := PackedFloat32Array()
		for id in vertices:
			pos.append(_position[id])
			norm.append(_normal[id])
			uv.append(_uv[id])
			for j in 4:
				bones.append(_bones[id * 4 + j])
				weights.append(_weights[id * 4 + j])
		var arrays := []
		arrays.resize(Mesh.ARRAY_MAX)
		arrays[Mesh.ARRAY_VERTEX] = pos
		arrays[Mesh.ARRAY_NORMAL] = norm
		arrays[Mesh.ARRAY_TEX_UV] = uv
		arrays[Mesh.ARRAY_BONES] = bones
		arrays[Mesh.ARRAY_WEIGHTS] = weights
		arrays[Mesh.ARRAY_INDEX] = elements
		var shapes: Array[Array] = []
		var mesh := face if has_morph else body
		if has_morph:
			# PMX vertex morphs only move positions. Supply valid absolute normals
			# for every target so the renderer preserves the skin lighting as weights mix.
			for offsets: Dictionary in _morphs.values():
				var target := pos.duplicate()
				for id in offsets:
					if local.has(id):
						target[local[id]] += offsets[id]
				var shape := []
				shape.resize(Mesh.ARRAY_MAX)
				shape[Mesh.ARRAY_VERTEX] = target
				shape[Mesh.ARRAY_NORMAL] = norm
				shapes.append(shape)
		mesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arrays, shapes)
		mesh.surface_set_material(mesh.get_surface_count() - 1, appearance.surfaces[surface])
	var skin: Skin = model.skeleton.create_skin_from_rest_transforms()
	for mesh in [body, face]:
		var instance := MeshInstance3D.new()
		instance.name = "Face" if mesh == face else "Body"
		model.skeleton.add_child(instance)
		instance.skeleton = NodePath("..")
		instance.mesh = mesh
		instance.skin = skin
		model.meshes.append(instance)
		if mesh == face:
			for role in EXPRESSION:
				var binds := []
				for shape in EXPRESSION[role]:
					binds.append([instance, instance.find_blend_shape_by_name(shape), EXPRESSION[role][shape]])
				model.expressions[role] = binds
	model.block_blink["relaxed"] = true


func load_into(path: String, model) -> bool:
	var file := FileAccess.open(path, FileAccess.READ)
	if file == null or file.get_length() != 6213067:
		return false
	_data = file.get_buffer(file.get_length())
	var hash := HashingContext.new()
	hash.start(HashingContext.HASH_SHA256)
	hash.update(_data)
	if hash.finish().hex_encode() != SOURCE_SHA256:
		return false
	for i in 4:
		_text()
	_read_vertices()
	var appearance = Materials.new()
	if not _read_materials(path.get_base_dir(), appearance):
		return false
	_read_rig(model)
	_read_morphs(appearance)
	_add_geometry(model, appearance)
	model.pmx_materials = appearance
	return true

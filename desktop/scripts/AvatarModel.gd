extends RefCounted
## Bind a supported character to the desktop’s humanoid, expression and motion interfaces.

const HUMANOID := ["hips", "spine", "chest", "upperChest", "neck", "head", "leftEye", "rightEye",
		"leftShoulder", "rightShoulder", "leftHand", "rightHand",
		"leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm",
		"leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg", "leftFoot", "rightFoot"]
const Manifest = preload("res://scripts/AvatarManifest.gd")
const MAX_BYTES := 128 * 1024 * 1024

var scene: Node3D
var skeleton: Skeleton3D
var bones := {}
## Finger roles are optional and are not automatically added to every base clip.
var finger_bones := {}
var hair: Array[int] = []
var spring_chains: Array[Array] = []
var spring_bones := {}
var garment_bones: Array[int] = []
var equipment_hinges: Array[int] = []
var expressions := {}
var pmx_materials
var motion_reference := {}
var block_blink := {}
var meshes: Array[MeshInstance3D] = []


func load_file(path: String) -> bool:
	if path.get_extension().to_lower() == "pmx":
		return preload("res://scripts/AngelaPmx.gd").new().load_into(path,self)
	var file := FileAccess.open(path, FileAccess.READ)
	if file == null or file.get_length() < 20 or file.get_length() > MAX_BYTES:
		return false
	var bytes := file.get_buffer(file.get_length())
	# This importer accepts self-contained GLB and VRM files. Never resolve an
	# attachment's URIs against the filesystem or a network location.
	var json_length := bytes.decode_u32(12)
	if bytes.decode_u32(0) != 0x46546c67 or bytes.decode_u32(4) != 2 or bytes.decode_u32(8) != bytes.size():
		return false
	if bytes.decode_u32(16) != 0x4e4f534a or json_length > bytes.size() - 20:
		return false
	var json := JSON.new()
	if json.parse(bytes.slice(20, 20 + json_length).get_string_from_utf8()) != OK:
		return false
	var meta: Variant = json.data
	if not meta is Dictionary or not Manifest.accepts(meta, path.get_extension().to_lower() == "vrm"):
		return false
	var state := GLTFState.new()
	state.create_animations = false
	var document := GLTFDocument.new()
	if document.append_from_buffer(bytes, "", state) != OK:
		return false
	scene = document.generate_scene(state) as Node3D
	if scene == null:
		return false
	if _bind_scene(meta, state):
		return true
	scene.free()
	scene = null
	return false


func _bind_scene(meta: Dictionary, state: GLTFState) -> bool:
	var rigs := scene.find_children("*", "Skeleton3D", true, false)
	for child in scene.find_children("*", "MeshInstance3D", true, false):
		if child.mesh:
			meshes.append(child)
	if rigs.is_empty() or meshes.is_empty():
		return false
	var extensions: Dictionary = meta.get("extensions", {})
	var vrm: Dictionary = extensions.get("VRMC_vrm", {})
	var human: Dictionary = vrm.get("humanoid", {}).get("humanBones", {})
	var finger_names := {}
	for side in ["left", "right"]:
		for digit in ["Thumb", "Index", "Middle", "Ring", "Little"]:
			var joints := ["Metacarpal", "Proximal", "Distal"] if digit == "Thumb" else ["Proximal", "Intermediate", "Distal"]
			for joint in joints:
				var role: String = side + digit + joint
				finger_names[role.to_lower()] = role
	skeleton = rigs[0]
	if human.has("hips"):
		var hips: GLTFNode = state.get_nodes()[int(human.hips.node)]
		var rigs_in_file := state.get_skeletons()
		if hips.skeleton < 0 or hips.skeleton >= rigs_in_file.size():
			return false
		skeleton = rigs_in_file[hips.skeleton].get_godot_skeleton()
		if skeleton == null or not rigs.has(skeleton):
			return false
		for role in human:
			var node: GLTFNode = state.get_nodes()[int(human[role].node)]
			if node.skeleton != hips.skeleton:
				return false
			var index := skeleton.find_bone(node.resource_name)
			if index < 0:
				return false
			if role in HUMANOID:
				bones[role] = index
			elif finger_names.has(String(role).to_lower()):
				finger_bones[role] = index
	# Plain GLB rigs can use the same humanoid role names (case-insensitive).
	for index in skeleton.get_bone_count():
		var name := String(skeleton.get_bone_name(index)).to_lower().replace("_", "").replace(" ", "")
		if finger_names.has(name) and not finger_bones.has(finger_names[name]):
			finger_bones[finger_names[name]] = index
		for role in HUMANOID:
			if not bones.has(role) and role.to_lower() == name:
				bones[role] = index
		if name == "hair":
			hair.append(index)
		if name in ["skirt", "coathem", "scarfroot"]:
			garment_bones.append(index)
		if name in ["visorhinge", "sensorhinge", "equipmenthinge"]:
			equipment_hinges.append(index)
	if not bones.has_all(["hips", "head"]):
		return false
	var ancestor := skeleton.get_bone_parent(bones.head)
	while ancestor >= 0 and ancestor != bones.hips:
		ancestor = skeleton.get_bone_parent(ancestor)
	if ancestor < 0:
		return false
	# Reserve every declared humanoid joint, including finger bones outside our role set.
	var reserved := {}
	for bone in human.values():
		reserved[_bone_for_node(state, int(bone.node))] = true
	for index in bones.values():
		reserved[index] = true
	for index in finger_bones.values():
		reserved[index] = true
	# Humanoid semantics take precedence over accessory name heuristics.
	hair.assign(hair.filter(func(i): return not reserved.has(i)))
	garment_bones.assign(garment_bones.filter(func(i): return not reserved.has(i)))
	equipment_hinges.assign(equipment_hinges.filter(func(i): return not reserved.has(i)))
	for index in equipment_hinges:
		reserved[index] = true
	for spring in extensions.get("VRMC_springBone", {}).get("springs", []):
		var joints: Array = spring.joints
		# Preserve a small fallback for accessory bones without a simulatable chain.
		for joint in joints.slice(0, 2):
			var index := _bone_for_node(state, int(joint.node))
			if index >= 0 and not reserved.has(index) and not garment_bones.has(index) and not hair.has(index):
				hair.append(index)
		_bind_spring(spring, state, reserved)
	return _bind_expressions(vrm.get("expressions", {}).get("preset", {}), state)


func _bind_spring(spring: Dictionary, state: GLTFState, reserved: Dictionary) -> void:
	# A linear, collision-free chain can be mapped to Godot without losing constraints.
	if spring.joints.size() < 2 or spring.has("center") or not spring.get("colliderGroups", []).is_empty():
		return
	var chain: Array = []
	var parent := -1
	for source in spring.joints:
		var index := _bone_for_node(state, int(source.node))
		if index < 0 or reserved.has(index) or spring_bones.has(index):
			return
		if parent >= 0 and skeleton.get_bone_parent(index) != parent:
			return
		if not skeleton.get_bone_global_rest(index).basis.get_scale().is_equal_approx(Vector3.ONE):
			return
		for field in ["dragForce", "stiffness", "gravityPower", "hitRadius"]:
			var number: Variant = source.get(field, 0.0)
			if not (number is int or number is float) or not is_finite(number) or number < 0:
				return
		var g: Variant = source.get("gravityDir", [0.0, -1.0, 0.0])
		if not g is Array or g.size() != 3 or not g.all(func(v): return (v is float or v is int) and is_finite(v)):
			return
		# VRM JSON numbers are doubles; Godot physics uses single-precision vectors.
		var forces := Vector2(source.get("stiffness", 1.0), source.get("gravityPower", 0.0))
		var direction := Vector3(g[0], g[1], g[2])
		if not is_finite(forces.length_squared()) or not is_finite(direction.length_squared()):
			return
		if forces.y > 0.0 and direction.is_zero_approx():
			return
		chain.append({"bone": index, "drag": clampf(source.get("dragForce", 0.5), 0.0, 1.0),
				"stiffness": forces.x, "gravity": forces.y, "direction": direction.normalized()})
		parent = index
	for joint in chain:
		spring_bones[joint.bone] = true
	spring_chains.append(chain)


func _bone_for_node(state: GLTFState, index: int) -> int:
	if index < 0 or index >= state.get_nodes().size():
		return -1
	return skeleton.find_bone(state.get_nodes()[index].resource_name)


func _bind_expressions(presets: Dictionary, state: GLTFState) -> bool:
	for key in presets:
		if presets[key].get("overrideBlink") == "block":
			block_blink[key] = true
		var bindings := []
		for bind in presets[key].get("morphTargetBinds", []):
			var index := int(bind.index)
			var mesh_id: int = state.get_nodes()[int(bind.node)].mesh
			if mesh_id < 0 or mesh_id >= state.get_meshes().size():
				return false
			var imported := state.get_meshes()[mesh_id].mesh
			if imported == null:
				return false
			var resource := imported.get_mesh()
			for mesh in meshes:
				if mesh.mesh == resource:
					if index >= mesh.get_blend_shape_count():
						return false
					bindings.append([mesh, index, float(bind.weight)])
		expressions[key] = bindings
	for key in ["blink", "blinkLeft", "blinkRight", "aa", "happy", "sad", "angry", "surprised", "confused"]:
		if expressions.has(key):
			continue
		var bindings := []
		for mesh in meshes:
			for index in mesh.get_blend_shape_count():
				if mesh.mesh.get_blend_shape_name(index).to_lower() == key.to_lower():
					bindings.append([mesh, index, 1.0])
		if not bindings.is_empty():
			expressions[key] = bindings
	return true


func bounds(relative_to: Node3D) -> AABB:
	var found := false
	var combined := AABB()
	for mesh in meshes:
		var transform := relative_to.global_transform.affine_inverse() * mesh.global_transform
		var box := transform * mesh.get_aabb()
		combined = combined.merge(box) if found else box
		found = true
	return combined

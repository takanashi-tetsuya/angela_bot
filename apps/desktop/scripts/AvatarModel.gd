extends RefCounted
## Bind runtime glTF nodes and VRM 1.0 semantic names to their Godot resources.

const HUMANOID := ["hips", "spine", "chest", "neck", "head", "leftEye", "rightEye",
		"leftShoulder", "rightShoulder", "leftHand", "rightHand",
		"leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm",
		"leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg"]
const Manifest = preload("res://scripts/AvatarManifest.gd")
const MAX_BYTES := 128 * 1024 * 1024

var scene: Node3D
var skeleton: Skeleton3D
var bones := {}
var hair: Array[int] = []
var garment_bones: Array[int] = []
var equipment_hinges: Array[int] = []
var expressions := {}
var block_blink := {}
var meshes: Array[MeshInstance3D] = []


func load_file(path: String) -> bool:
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
	# Plain GLB rigs can use the same humanoid role names (case-insensitive).
	for index in skeleton.get_bone_count():
		var name := String(skeleton.get_bone_name(index)).to_lower().replace("_", "").replace(" ", "")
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
	for spring in extensions.get("VRMC_springBone", {}).get("springs", []):
		for joint in spring.get("joints", []).slice(0, 2):
			var index := _bone_for_node(state, int(joint.node))
			if index >= 0 and not hair.has(index):
				hair.append(index)
	return _bind_expressions(vrm.get("expressions", {}).get("preset", {}), state)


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
	for key in ["blink", "aa", "happy", "sad", "angry", "surprised", "confused"]:
		if expressions.has(key):
			continue
		var bindings := []
		for mesh in meshes:
			for index in mesh.get_blend_shape_count():
				if mesh.mesh.get_blend_shape_name(index).to_lower() == key:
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

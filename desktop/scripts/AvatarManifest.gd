extends RefCounted
## Validate the JSON references consumed by the humanoid importer before engine import.

const EXTENSIONS := ["VRMC_vrm", "VRMC_springBone", "VRMC_materials_mtoon",
		"KHR_materials_unlit", "KHR_materials_emissive_strength", "KHR_materials_pbrSpecularGlossiness",
		"KHR_texture_transform", "KHR_mesh_quantization", "KHR_texture_basisu", "EXT_texture_webp"]
const REQUIRED_VRM_BONES := ["hips", "spine", "head", "leftUpperArm", "rightUpperArm",
		"leftLowerArm", "rightLowerArm", "leftHand", "rightHand", "leftUpperLeg", "rightUpperLeg",
		"leftLowerLeg", "rightLowerLeg", "leftFoot", "rightFoot"]


static func accepts(meta: Dictionary, require_vrm: bool) -> bool:
	if not _embedded_data_only(meta):
		return false
	for key in ["nodes", "meshes", "skins", "scenes"]:
		if not _objects(meta.get(key)) or meta[key].is_empty():
			return false
	if not _valid_rig(meta):
		return false
	var extensions: Dictionary = meta.get("extensions", {})
	if require_vrm and not extensions.has("VRMC_vrm"):
		return false
	if extensions.has("VRMC_vrm") and not _valid_vrm(extensions.VRMC_vrm, meta):
		return false
	return not extensions.has("VRMC_springBone") or _valid_springs(extensions.VRMC_springBone, meta.nodes.size())


static func _embedded_data_only(meta: Dictionary) -> bool:
	for key in ["extensionsUsed", "extensionsRequired"]:
		if not meta.get(key, []) is Array:
			return false
		for extension in meta.get(key, []):
			if extension not in EXTENSIONS:
				return false
	var pending: Array = [meta]
	while not pending.is_empty():
		var value: Variant = pending.pop_back()
		if value is Array:
			pending.append_array(value)
		elif value is Dictionary:
			if value.has("uri") and (not value.uri is String or not value.uri.begins_with("data:")):
				return false
			if value.has("script") or not value.get("extensions", {}) is Dictionary:
				return false
			for extension in value.get("extensions", {}):
				if extension not in EXTENSIONS or not value.extensions[extension] is Dictionary:
					return false
			pending.append_array(value.values())
	return true


# Godot decodes JSON numbers as floats. Check range before integer conversion.
static func _index(value: Variant, count: int) -> bool:
	return (value is float or value is int) and value >= 0 and value < count and value == floor(value)


static func _indices(items: Variant, count: int) -> bool:
	return items is Array and items.all(func(item): return _index(item, count))


static func _objects(items: Variant) -> bool:
	return items is Array and items.all(func(item): return item is Dictionary)


static func _valid_rig(meta: Dictionary) -> bool:
	var nodes: Array = meta.nodes
	var children := {}
	for node in nodes:
		if node.has("mesh") and not _index(node.mesh, meta.meshes.size()):
			return false
		if node.has("skin") and (not node.has("mesh") or not _index(node.skin, meta.skins.size())):
			return false
		if not _indices(node.get("children", []), nodes.size()):
			return false
		for child in node.get("children", []):
			if children.has(int(child)):
				return false
			children[int(child)] = true
	# Godot walks node hierarchies recursively. Reject cycles before handing it the document.
	var roots: Array[int] = []
	for i in nodes.size():
		if not children.has(i):
			roots.append(i)
	var visited := 0
	while not roots.is_empty():
		var i: int = roots.pop_back()
		visited += 1
		for child in nodes[i].get("children", []):
			roots.append(int(child))
	if visited != nodes.size():
		return false
	if meta.has("scene") and not _index(meta.scene, meta.scenes.size()):
		return false
	for scene in meta.scenes:
		if not _indices(scene.get("nodes", []), nodes.size()):
			return false
		for root_node in scene.get("nodes", []):
			if children.has(int(root_node)):
				return false
	for skin in meta.skins:
		if not _indices(skin.get("joints"), nodes.size()) or skin.joints.is_empty():
			return false
		var joints := {}
		for joint in skin.joints:
			if joints.has(int(joint)):
				return false
			joints[int(joint)] = true
		if skin.has("inverseBindMatrices"):
			if not meta.get("accessors") is Array or not _index(skin.inverseBindMatrices, meta.accessors.size()):
				return false
		if skin.has("skeleton") and not _index(skin.skeleton, nodes.size()):
			return false
	for mesh in meta.meshes:
		if not _objects(mesh.get("primitives")) or mesh.primitives.is_empty():
			return false
	return true


static func _valid_vrm(vrm: Dictionary, meta: Dictionary) -> bool:
	if vrm.get("specVersion") != "1.0" or not vrm.get("humanoid") is Dictionary:
		return false
	var human: Variant = vrm.humanoid.get("humanBones")
	if not human is Dictionary or not human.has_all(REQUIRED_VRM_BONES):
		return false
	var assigned := {}
	for bone in human.values():
		if not bone is Dictionary or not _index(bone.get("node"), meta.nodes.size()) or assigned.has(bone.node):
			return false
		assigned[bone.node] = true
	var expressions: Variant = vrm.get("expressions", {})
	if not expressions is Dictionary:
		return false
	for group in ["preset", "custom"]:
		var definitions: Variant = expressions.get(group, {})
		if not definitions is Dictionary:
			return false
		for expression in definitions.values():
			if not expression is Dictionary or not _valid_expression(expression, meta):
				return false
	return true


static func _valid_expression(expression: Dictionary, meta: Dictionary) -> bool:
	if expression.get("overrideBlink", "none") not in ["none", "blend", "block"]:
		return false
	var bindings: Variant = expression.get("morphTargetBinds", [])
	if not _objects(bindings):
		return false
	for bind in bindings:
		if not _index(bind.get("node"), meta.nodes.size()):
			return false
		var node: Dictionary = meta.nodes[int(bind.node)]
		if not node.has("mesh"):
			return false
		var weight: Variant = bind.get("weight")
		if not (weight is float or weight is int) or not is_finite(weight) or weight < 0 or weight > 1:
			return false
		for primitive in meta.meshes[int(node.mesh)].primitives:
			var targets: Variant = primitive.get("targets")
			if not targets is Array or not _index(bind.get("index"), targets.size()):
				return false
	return true


static func _valid_springs(extension: Dictionary, node_count: int) -> bool:
	if extension.get("specVersion") != "1.0":
		return false
	for key in ["colliders", "colliderGroups", "springs"]:
		if not _objects(extension.get(key, [])):
			return false
	for collider in extension.get("colliders", []):
		if not _index(collider.get("node"), node_count):
			return false
	for group in extension.get("colliderGroups", []):
		if not _indices(group.get("colliders"), extension.get("colliders", []).size()):
			return false
	for spring in extension.get("springs", []):
		if spring.has("center") and not _index(spring.center, node_count):
			return false
		if not _indices(spring.get("colliderGroups", []), extension.get("colliderGroups", []).size()):
			return false
		if not _objects(spring.get("joints")) or spring.joints.is_empty():
			return false
		for joint in spring.joints:
			if not _index(joint.get("node"), node_count):
				return false
	return true

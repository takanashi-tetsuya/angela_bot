extends RefCounted
## Configure native spring chains after the anatomical SkeletonModifier3D.

## VRM's small restoring forces can leave long chains folded for several seconds
## under Godot's solver after a change in hip height. Keep the response bounded
## while preserving the authored stiffness differences between joints.
const RESTORING_BIAS := 8.0
const POSE_INFLUENCE := 0.30

static func install(model) -> SpringBoneSimulator3D:
	var rig: Skeleton3D = model.skeleton
	if model.spring_chains.is_empty() or not rig.global_basis.get_scale().is_equal_approx(Vector3.ONE):
		model.spring_bones.clear()
		return null
	var springs := SpringBoneSimulator3D.new()
	springs.name = "SecondaryMotion"
	springs.influence = POSE_INFLUENCE
	rig.add_child(springs)
	springs.setting_count = model.spring_chains.size()
	for i in springs.setting_count:
		var chain: Array = model.spring_chains[i]
		springs.set_root_bone(i, chain.front().bone)
		springs.set_end_bone(i, chain.back().bone)
		springs.set_individual_config(i, true)
		for j in springs.get_joint_count(i):
			var joint: Dictionary = chain[j]
			springs.set_joint_drag(i, j, joint.drag)
			springs.set_joint_stiffness(i, j, RESTORING_BIAS + joint.stiffness)
			springs.set_joint_gravity(i, j, joint.gravity)
			if joint.gravity > 0.0:
				springs.set_joint_gravity_direction(i, j, joint.direction)
	springs.reset()
	return springs

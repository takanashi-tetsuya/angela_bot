extends RefCounted
## The base state machine feeds two disjoint, bone-filtered native OneShots.

const Layer = preload("res://scripts/motion/GestureLayer.gd")
var lanes := {"upper":Layer.new(), "head":Layer.new()}
var playback: AnimationNodeStateMachinePlayback


func setup(tree: AnimationTree, catalog) -> void:
	var graph := AnimationNodeBlendTree.new()
	var base := AnimationNodeStateMachine.new()
	var bases: Array[String] = []
	for id: String in catalog.entries:
		if catalog.entries[id].layer != "base":
			continue
		var animation := AnimationNodeAnimation.new()
		animation.animation = id
		base.add_node(id, animation)
		bases.append(id)
	for destination in bases:
		for source in bases:
			if source == destination:
				continue
			var transition := AnimationNodeStateMachineTransition.new()
			transition.xfade_time = maxf(catalog.entries[source].fade, catalog.entries[destination].fade)
			base.add_transition(source, destination, transition)
	graph.add_node("Base", base)
	var input := "Base"
	for name: String in lanes:
		input = lanes[name].setup(name, tree, graph, catalog, input)
	graph.connect_node("output", 0, input)
	tree.tree_root = graph
	tree.active = true
	playback = tree.get("parameters/Base/playback")
	playback.start("idle")


func set_base(id: String) -> void:
	playback.travel(id)
	for lane in lanes.values():
		lane.on_base_changed(id)

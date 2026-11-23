extends RefCounted
## The base state machine feeds two disjoint, bone-filtered native OneShots.

const Layer = preload("res://scripts/motion/GestureLayer.gd")
var lanes := {"upper":Layer.new(), "head":Layer.new()}
var playback: AnimationNodeStateMachinePlayback
var _base := AnimationNodeStateMachine.new()


func setup(tree: AnimationTree, catalog) -> void:
	var graph := AnimationNodeBlendTree.new()
	var bases: Array[String] = []
	for id: String in catalog.entries:
		if catalog.entries[id].layer != "base":
			continue
		var animation := AnimationNodeAnimation.new()
		animation.animation = id
		_base.add_node(id, animation)
		bases.append(id)
	for destination in bases:
		for source in bases:
			if source == destination:
				continue
			var transition := AnimationNodeStateMachineTransition.new()
			transition.xfade_time = maxf(catalog.entries[source].fade, catalog.entries[destination].fade)
			_base.add_transition(source, destination, transition)
	graph.add_node("Base", _base)
	graph.add_node("BaseSeek", AnimationNodeTimeSeek.new())
	graph.connect_node("BaseSeek", 0, "Base")
	graph.add_node("BaseSpeed", AnimationNodeTimeScale.new())
	graph.connect_node("BaseSpeed", 0, "BaseSeek")
	var input := "BaseSpeed"
	for name: String in lanes:
		input = lanes[name].setup(name, tree, graph, catalog, input)
	graph.connect_node("output", 0, input)
	tree.tree_root = graph
	tree.active = true
	playback = tree.get("parameters/Base/playback")
	playback.start("idle")


func set_base(id: String, direct: bool) -> void:
	if direct:
		playback.start(id)
	else:
		playback.travel(id)
	for lane in lanes.values():
		lane.on_base_changed(id)


func set_transition_duration(seconds: float, catalog) -> void:
	for i in _base.get_transition_count():
		var duration := seconds
		if duration < 0.0:
			var source = catalog.entries[_base.get_transition_from(i)]
			var destination = catalog.entries[_base.get_transition_to(i)]
			duration = maxf(source.fade, destination.fade)
		_base.get_transition(i).xfade_time = duration

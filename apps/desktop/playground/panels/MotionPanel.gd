extends VBoxContainer
## Controls the same AnimationPlayer and filtered OneShot lanes as the desktop pet.

# Labels describe known roles; the library decides which IDs can actually play.
const NAMES := {
	"idle": "站立", "stand": "站立", "walk": "行走", "formal_walk": "正式步態",
	"seated": "坐姿", "sit": "坐姿", "rest": "休息", "turn": "轉身",
	"think": "思考", "speak": "說話", "work": "工作", "remind": "提醒",
	"confused": "困惑", "attentive": "專注",
	"fold_arms": "抱胸", "hand_on_hip": "叉腰", "point": "指向",
	"palm_up": "攤手", "wave": "揮手", "explain": "解釋", "reach_forward": "向前伸手",
	"gather_hands": "合手", "shrug": "聳肩", "nod": "點頭", "tilt": "歪頭", "look_down": "低頭",
}
const EXPECTED := {
	"base": [["idle", "stand"], ["walk"], ["seated", "sit"], ["rest"], ["turn", "turn_left", "turn_right"]],
	"upper": [["fold_arms"], ["hand_on_hip"], ["point"], ["palm_up"], ["wave"], ["explain"]],
}
const LAYERS := {"upper": "上半身手勢", "head": "頭部動作"}

var _avatar
var _motion
var _pickers := {}
var _play_buttons := {}
var _cancel_buttons := {}
var _strength_sliders := {}
var _weight_values := {}
var _gesture_info := {}
var _timeline: HSlider
var _time: Label
var _speed: HSlider
var _speed_value: Label
var _transition: HSlider
var _transition_value: Label
var _restore_fade: Button
var _pause: Button
var _loop: CheckBox
var _scrubbing := false
var _syncing := false
var _until_refresh := 0.0


func _ready() -> void:
	size_flags_horizontal = Control.SIZE_EXPAND_FILL
	add_theme_constant_override("separation", 7)
	_build_base()
	for layer: String in LAYERS:
		_build_gesture(layer)


func bind(avatar) -> void:
	_avatar = avatar
	_motion = avatar.motion
	_motion.enable_transport()
	var available: Dictionary = _motion.snapshot().available
	for layer: String in _pickers:
		_fill(_pickers[layer], available.get(layer, []), layer)
	_select_id(_pickers.base, _motion.action)
	_refresh()


func _build_base() -> void:
	_heading("基礎動作")
	var picker := _picker("BaseMotion", "基礎動作")
	picker.item_selected.connect(func(_index): _play_base())
	_pickers.base = picker
	add_child(picker)
	var transport := _row()
	var play := _button("Play", "播放", _play_base)
	_pause = _button("Pause", "暫停", func():
		_motion.pause_base()
		_refresh()
	)
	var stop := _button("Stop", "停止", func():
		_motion.stop_base()
		_refresh()
	)
	stop.tooltip_text = "回到目前基礎動作的開頭並停止播放"
	for button: Button in [play, _pause, stop]:
		button.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		transport.add_child(button)
	_loop = CheckBox.new()
	_loop.name = "Loop"
	_loop.text = "循環"
	_loop.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_loop.toggled.connect(func(enabled):
		_motion.set_looping(enabled)
		_refresh()
	)
	transport.add_child(_loop)
	add_child(transport)

	var time_row := _row()
	var title := _label("時間軸")
	title.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	time_row.add_child(title)
	_time = _label("")
	_time.name = "TimeReadout"
	time_row.add_child(_time)
	add_child(time_row)
	_timeline = _slider("Timeline", "基礎動作時間軸（秒）", 0, 1, 0.005, 0)
	_timeline.drag_started.connect(func(): _scrubbing = true)
	_timeline.drag_ended.connect(func(_changed):
		_scrubbing = false
		_refresh()
	)
	_timeline.value_changed.connect(_seek)
	add_child(_timeline)

	_speed = _slider("Speed", "播放速度", 0.1, 3, 0.05, 1)
	_speed_value = _setting("速度", _speed)
	_speed.value_changed.connect(func(value):
		_motion.set_playback_speed(value)
		_refresh()
	)
	_transition = _slider("Transition", "基礎動作切換時的混合秒數", 0, 2, 0.01, 0.18)
	_restore_fade = _button("RestoreTransition", "還原", func():
		_motion.set_transition_duration(-1)
		_refresh()
	)
	_restore_fade.flat = true
	_restore_fade.tooltip_text = "使用動作庫設定的過渡時間"
	_transition_value = _setting("過渡", _transition, _restore_fade)
	_transition.value_changed.connect(func(value):
		_motion.set_transition_duration(value)
		_refresh()
	)


func _build_gesture(layer: String) -> void:
	add_child(HSeparator.new())
	_heading(LAYERS[layer])
	var prefix := layer.capitalize()
	var picker := _picker(prefix + "Motion", LAYERS[layer])
	picker.item_selected.connect(func(_index): _refresh())
	_pickers[layer] = picker
	add_child(picker)
	var actions := _row()
	var play := _button("Play" + prefix, "播放一次", _play_gesture.bind(layer))
	var cancel := _button("Cancel" + prefix, "取消", _cancel_gesture.bind(layer))
	_play_buttons[layer] = play
	_cancel_buttons[layer] = cancel
	play.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	cancel.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	actions.add_child(play)
	actions.add_child(cancel)
	add_child(actions)
	var strength := _slider(prefix + "Strength", LAYERS[layer] + "混合權重", 0, 1, 0.01, 1)
	_strength_sliders[layer] = strength
	_weight_values[layer] = _setting("權重", strength)
	strength.value_changed.connect(func(value):
		_motion.set_layer_strength(layer, value)
		_refresh()
	)
	var detail := _label("")
	detail.name = prefix + "Info"
	detail.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_gesture_info[layer] = detail
	add_child(detail)


func _process(delta: float) -> void:
	if not is_visible_in_tree() or _motion == null:
		return
	_until_refresh -= delta
	if _until_refresh <= 0:
		_refresh()


func _refresh() -> void:
	if _motion == null or _syncing:
		return
	_until_refresh = 0.1
	_syncing = true
	var state: Dictionary = _motion.transport_state()
	var live: Dictionary = _motion.snapshot()
	_pause.disabled = not state.playing
	_loop.set_pressed_no_signal(state.loop)
	_speed.set_value_no_signal(state.speed)
	_speed_value.text = "%.2f×" % state.speed
	var fade: float = _motion.catalog.entries[state.base].fade if state.transition < 0 else state.transition
	_transition.set_value_no_signal(fade)
	_transition_value.text = "%.2f 秒" % fade
	_restore_fade.disabled = state.transition < 0
	_timeline.max_value = maxf(state.duration, 0.001)
	if not _scrubbing:
		_timeline.set_value_no_signal(state.position)
	var position: float = _timeline.value if _scrubbing else state.position
	_time.text = "%.2f / %.2f 秒" % [position, state.duration]
	for layer: String in LAYERS:
		_sync_layer(layer, state, live)
	_syncing = false


func _sync_layer(layer: String, state: Dictionary, live: Dictionary) -> void:
	var selected := _selected(_pickers[layer])
	var playing := String(live.gestures.get(layer, ""))
	var blocker: String = _motion.gesture_blocker(selected)
	var hint := ""
	if not selected.is_empty():
		var spec = _motion.catalog.entries[selected]
		match blocker:
			"cooldown":
				hint = "冷卻 %.1f 秒" % float(live.cooldowns.get(selected, 0))
			"state":
				hint = "適用姿態　" + "、".join(spec.states)
			"priority":
				hint = "目前手勢的優先級較高或相同"
		var mask := PackedStringArray()
		for role in spec.mask:
			if _motion.catalog.tracks_by_role.has(role) and spec.tracks.has(role):
				mask.append(role)
		_pickers[layer].tooltip_text = "骨骼遮罩　" + "、".join(mask)
		if hint.is_empty() and playing.is_empty():
			hint = "%d 根骨骼 · %.2f 秒" % [mask.size(), spec.duration]
	_play_buttons[layer].disabled = not blocker.is_empty()
	_cancel_buttons[layer].disabled = playing.is_empty()
	_strength_sliders[layer].editable = not _pickers[layer].disabled
	_strength_sliders[layer].set_value_no_signal(state.strength[layer])
	_weight_values[layer].text = "%.0f%%" % (100.0 * float(state.strength[layer]))
	var parts := PackedStringArray()
	if not playing.is_empty():
		parts.append("播放中　%s · 混合 %.0f%%" % [playing, 100.0 * float(live.weights[layer])])
	if not hint.is_empty():
		parts.append(hint)
	_gesture_info[layer].text = "　".join(parts)


func _seek(value: float) -> void:
	if _syncing or _motion == null:
		return
	_motion.seek_base(value)
	_refresh()


func _play_base() -> void:
	var id := _selected(_pickers.base)
	if not id.is_empty() and _motion.play_base(id):
		_avatar.set_action(id)
		_refresh()


func _play_gesture(layer: String) -> void:
	var id := _selected(_pickers[layer])
	if not id.is_empty():
		_motion.play_gesture(id)
		_refresh()


func _cancel_gesture(layer: String) -> void:
	var id := String(_motion.snapshot().gestures.get(layer, ""))
	if not id.is_empty():
		_motion.cancel_gesture(id)
	_refresh()


func _fill(picker: OptionButton, ids: Array, layer: String) -> void:
	picker.clear()
	for id: String in ids:
		var caption: String = "%s · %s" % [NAMES[id], id] if NAMES.has(id) else id
		picker.add_item(caption)
		picker.set_item_metadata(picker.item_count - 1, id)
	for aliases: Array in EXPECTED.get(layer, []):
		if aliases.any(func(id): return id in ids):
			continue
		picker.add_item("%s · 未提供" % NAMES[aliases[0]])
		picker.set_item_disabled(picker.item_count - 1, true)
	picker.disabled = ids.is_empty()
	if picker.disabled:
		picker.add_item("模型無可用動作")
		picker.select(picker.item_count - 1)


func _select_id(picker: OptionButton, id: String) -> void:
	for i in picker.item_count:
		if picker.get_item_metadata(i) == id:
			picker.select(i)
			return


func _selected(picker: OptionButton) -> String:
	if picker.selected < 0 or picker.disabled or picker.is_item_disabled(picker.selected):
		return ""
	return String(picker.get_item_metadata(picker.selected))


func _heading(caption: String) -> void:
	var label := Label.new()
	label.text = caption
	label.add_theme_font_size_override("font_size", 16)
	add_child(label)


func _row() -> HBoxContainer:
	var row := HBoxContainer.new()
	row.add_theme_constant_override("separation", 7)
	return row


func _label(caption: String) -> Label:
	var label := Label.new()
	label.text = caption
	label.add_theme_font_size_override("font_size", 13)
	label.self_modulate.a = 0.78
	return label


func _picker(node_name: String, caption: String) -> OptionButton:
	var picker := OptionButton.new()
	picker.name = node_name
	picker.accessibility_name = caption
	picker.fit_to_longest_item = false
	picker.clip_text = true
	return picker


func _button(node_name: String, caption: String, action: Callable) -> Button:
	var button := Button.new()
	button.name = node_name
	button.text = caption
	button.pressed.connect(action)
	return button


func _slider(node_name: String, caption: String, low: float, high: float, increment: float, initial: float) -> HSlider:
	var slider := HSlider.new()
	slider.name = node_name
	slider.accessibility_name = caption
	slider.min_value = low
	slider.max_value = high
	slider.step = increment
	slider.value = initial
	slider.custom_minimum_size = Vector2(70, 25)
	slider.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	return slider


func _setting(caption: String, slider: HSlider, extra: Control = null) -> Label:
	var row := _row()
	var title := _label(caption)
	title.custom_minimum_size.x = 38
	row.add_child(title)
	row.add_child(slider)
	var readout := _label("")
	readout.custom_minimum_size.x = 55
	readout.horizontal_alignment = HORIZONTAL_ALIGNMENT_RIGHT
	row.add_child(readout)
	if extra:
		row.add_child(extra)
	add_child(row)
	return readout

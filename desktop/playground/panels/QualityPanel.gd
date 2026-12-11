extends ScrollContainer

const Sequence = preload("res://playground/quality/QualitySequence.gd")
const Diagnostics = preload("res://playground/quality/PoseDiagnostics.gd")
const Overlay = preload("res://playground/quality/BoneOverlay.gd")
const FEATURES := {"coordinator":"全身協調", "ik":"手腳 IK", "micro":"呼吸與微動作", "secondary":"髮衣次級運動"}
const LABELS := {"step_deg":"單幀旋轉 °", "speed_deg_s":"角速度 °/s", "accel_deg_s2":"角加速度 °/s²",
	"rom_excess_deg":"超出參考角 °", "foot_drift_cm":"站姿腳掌位移 cm", "torso_overlap_cm":"手肘／腕進入軀幹 cm",
	"writer_conflicts":"手勢遮罩重疊"}
signal replay_requested(configuration: Dictionary)

var avatar
var observer := Diagnostics.new()
var sequence := Sequence.new()
var overlay := Overlay.new()
var _body := VBoxContainer.new()
var _first := OptionButton.new()
var _second := OptionButton.new()
var _when := SpinBox.new()
var _preset := OptionButton.new()
var _cap := OptionButton.new()
var _inertial := CheckButton.new()
var _features := {}
var _bone := OptionButton.new()
var _show_bones := CheckButton.new()
var _record := CheckButton.new()
var _status := Label.new()
var _layers := Label.new()
var _kinematics := Label.new()
var _metrics := Label.new()
var _dialog := FileDialog.new()
var _frames: Array = []
var _recorded_role := ""
var _running := false
var _refresh_in := 0.0
var _dt := 0.0
var _settling := 0.0
var _configuration := {}
var _frozen := false
var _freeze_next := false


func bind(target, stage: Control) -> void:
	avatar = target
	observer.bind(target)
	overlay.diagnostics = observer
	overlay.mouse_filter = Control.MOUSE_FILTER_IGNORE
	stage.add_child(overlay)
	overlay.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	overlay.hide()
	horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	_body.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	var margin := MarginContainer.new()
	for side in ["top","left","bottom","right"]:
		margin.add_theme_constant_override("margin_"+side,12)
	margin.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	add_child(margin)
	margin.add_child(_body)
	_body.add_theme_constant_override("separation",6)
	_build_controls()
	avatar.model.skeleton.skeleton_updated.connect(func():
		if is_visible_in_tree() and _settling <= 0 and not _frozen:
			observer.capture()
	)
	visibility_changed.connect(func(): overlay.visible = is_visible_in_tree() and _show_bones.button_pressed)
	# The timed command is delivered before the production transport evaluates this frame.
	process_priority = -2


func _build_controls() -> void:
	_title("動作銜接")
	for entry: String in avatar.motion.catalog.entries:
		_first.add_item(entry)
		_second.add_item(entry)
	_select(_first,"wave")
	_select(_second,"fold_arms")
	_choice("起始動作",_first)
	_choice("接續動作",_second)
	_when.min_value = 0
	_when.max_value = 10
	_when.step = 0.01
	_when.value = 0.55
	_when.suffix = "s"
	_choice("開始接續的時間",_when)
	_button("從頭播放這組動作",func(): _request("pair"))
	_button("立即打斷，接續所選動作",interrupt_now)
	_inertial.text = "慣性轉場"
	_inertial.button_pressed = true
	_inertial.toggled.connect(func(on): avatar.motion.set_inertialization(on))
	_body.add_child(_inertial)
	_inertial.disabled = not avatar.motion.has_method("set_inertialization")
	_title("自然度測試")
	for id in Sequence.TITLES:
		_preset.add_item("%s · %s" % [id,Sequence.TITLES[id]])
		_preset.set_item_metadata(_preset.item_count - 1,id)
	_choice("測試序列",_preset)
	for fps in [30,60,144]:
		_cap.add_item(str(fps))
	_cap.select(1)
	_cap.item_selected.connect(func(i): Engine.max_fps = int(_cap.get_item_text(i)))
	_choice("預覽 FPS 上限",_cap)
	_button("從初始姿態重播",func(): _request(_preset.get_selected_metadata()))
	_button("停止序列",stop)
	for feature: String in FEATURES:
		var check := CheckButton.new()
		check.text = FEATURES[feature]
		check.button_pressed = true
		check.disabled = not avatar.local_pose.has_method("set_feature")
		if feature == "ik" and not check.disabled and avatar.local_pose.constraints.chains.is_empty():
			check.disabled = true
			check.tooltip_text = "這個模型沒有可綁定的肩肘腕或髖膝足三節鏈"
			check.button_pressed = false
			avatar.local_pose.set_feature(feature,false)
		if feature == "secondary" and avatar.model.spring_chains.is_empty() and avatar.model.hair.is_empty() and avatar.model.garment_bones.is_empty():
			check.disabled = true
			check.tooltip_text = "這個模型沒有可綁定的頭髮或衣物骨骼"
		check.toggled.connect(func(on): avatar.local_pose.set_feature(feature,on))
		_features[feature] = check
		_body.add_child(check)
	_status.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_body.add_child(_status)
	_title("最終骨骼診斷")
	for role in observer.indices:
		_bone.add_item(role)
	_select(_bone,"rightUpperArm")
	_choice("觀察骨骼",_bone)
	_show_bones.text = "在角色上顯示骨架"
	_show_bones.toggled.connect(func(on): overlay.visible = on and is_visible_in_tree())
	_body.add_child(_show_bones)
	for label in [_kinematics,_layers,_metrics]:
		label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
		label.add_theme_font_size_override("font_size",13)
		_body.add_child(label)
	_record.text = "錄製所選骨骼的逐幀樣本"
	_record.toggled.connect(func(on):
		if on:
			_frames.clear()
			_recorded_role = _bone.get_item_text(_bone.selected)
		_bone.disabled = on
	)
	_body.add_child(_record)
	_button("清除量測",func():
		_frozen = false
		_freeze_next = false
		observer.reset()
		_frames.clear()
	)
	_button("匯出診斷 JSON",func():
		_dialog.current_file = "angela-motion-quality.json"
		_dialog.popup_centered_ratio(0.75)
	)
	_dialog.file_mode = FileDialog.FILE_MODE_SAVE_FILE
	_dialog.access = FileDialog.ACCESS_FILESYSTEM
	_dialog.filters = PackedStringArray(["*.json ; JSON"])
	_dialog.file_selected.connect(func(path): save_report(path))
	add_child(_dialog)


func _choice(caption: String, control: Control) -> void:
	var row := HBoxContainer.new()
	var label := Label.new()
	label.text = caption
	label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	row.add_child(label)
	control.accessibility_name = caption
	row.add_child(control)
	_body.add_child(row)


func _title(caption: String) -> void:
	var title := Label.new()
	title.text = caption
	title.add_theme_font_size_override("font_size",16)
	_body.add_child(title)


func _button(caption: String, callback: Callable) -> void:
	var b := Button.new()
	b.text = caption
	b.pressed.connect(callback)
	_body.add_child(b)


func _select(control: OptionButton, value: String) -> void:
	for i in control.item_count:
		if control.get_item_text(i) == value:
			control.select(i)
			return


func _request(id: String) -> void:
	var toggles := {}
	for key in _features:
		toggles[key] = _features[key].button_pressed
	replay_requested.emit({"id":id, "first":_first.get_item_text(_first.selected),
		"second":_second.get_item_text(_second.selected), "when":_when.value, "fps":_cap.selected,
		"inertial":_inertial.button_pressed, "toggles":toggles, "record":_record.button_pressed,
		"bone":_bone.get_item_text(_bone.selected), "overlay":_show_bones.button_pressed})


func replay(config: Dictionary) -> void:
	_configuration = config.duplicate(true)
	_select(_first,config.first)
	_select(_second,config.second)
	_select(_bone,config.bone)
	_when.value = config.when
	_cap.select(config.fps)
	Engine.max_fps = int(_cap.get_item_text(_cap.selected))
	_inertial.button_pressed = config.inertial
	_show_bones.button_pressed = config.overlay
	_record.button_pressed = config.record
	for key in config.toggles:
		_features[key].button_pressed = config.toggles[key]
	Sequence.prepare(avatar)
	sequence.start(config.id,config.first,config.second,config.when)
	for i in _preset.item_count:
		if _preset.get_item_metadata(i) == config.id:
			_preset.select(i)
	observer.reset()
	_frames.clear()
	_settling = 0.5
	_running = true
	_frozen = false
	_freeze_next = false


func interrupt_now() -> void:
	_frozen = false
	_freeze_next = false
	var id := _second.get_item_text(_second.selected)
	var ok := sequence.apply(avatar,"motion",id)
	_status.text = ("已接續 " if ok else "無法接續 ") + id


func stop() -> void:
	_running = false
	avatar.clear_voice_mouth()
	avatar.reset_activity()
	_status.text = "序列已停止"


func _process(delta: float) -> void:
	if avatar == null:
		return
	if is_visible_in_tree() and observer.fresh and _dt > 0 and _settling <= 0:
		_observe()
		if _freeze_next:
			_frozen = true
			_freeze_next = false
	_dt = delta
	if not is_visible_in_tree():
		if _running:
			stop()
		return
	if _running and _settling > 0.0:
		_settling -= delta
		if _settling <= 0:
			observer.reset()
			_frames.clear()
		return
	if _running:
		_running = sequence.step(avatar,delta)
		_status.text = "%s   %.2f / %.2f s" % [sequence.id,sequence.elapsed,sequence.duration]
		if not _running:
			_status.text += "　播放完畢"
			_freeze_next = true
	_refresh_in -= delta
	if _refresh_in <= 0:
		_refresh_in = 0.14
		_refresh()


func _observe() -> void:
	observer.sample(_dt)
	overlay.selected = _bone.get_item_text(_bone.selected)
	if overlay.visible:
		overlay.queue_redraw()
	if _record.button_pressed and _frames.size() < 20000:
		_frames.append([observer.clock, observer.pose.get(_recorded_role,0), observer.velocity.get(_recorded_role,0)])
		if _frames.size() == 20000:
			_record.button_pressed = false
			_status.text = "已錄滿 20,000 幀，可匯出 JSON"


func _refresh() -> void:
	var state: Dictionary = avatar.motion_snapshot()
	var proc: Dictionary = state.procedural
	var bone := _bone.get_item_text(_bone.selected)
	_kinematics.text = "%s   距 Rest %.2f°   速度 %.1f°/s" % [bone,observer.pose.get(bone,0),observer.velocity.get(bone,0)]
	var path: NodePath = avatar.motion.catalog.tracks_by_role[bone]
	var base_clip: Animation = avatar.motion.get_animation(state.base)
	var sources := PackedStringArray()
	if base_clip.find_track(path,Animation.TYPE_ROTATION_3D) >= 0:
		sources.append(state.base)
	if observer.lane_writers.has(bone):
		sources.append(state.gestures[observer.lane_writers[bone]])
	_kinematics.text += "\n局部旋轉向量 %s　速度 %s\n剪輯寫入　%s" % [
		observer.pose_vector.get(bone,Vector3.ZERO).snapped(Vector3.ONE*0.1),
		observer.velocity_vector.get(bone,Vector3.ZERO).snapped(Vector3.ONE*0.1),
		" → ".join(sources) if not sources.is_empty() else "無啟用軌道"]
	var phases: Dictionary = state.get("phases",{})
	var lines := PackedStringArray()
	for layer in ["base","upper","head"]:
		var clip: String = state.base if layer == "base" else state.gestures.get(layer,"")
		lines.append("%s  %s   %.0f%%   %s" % [layer,clip if clip else "—",100.0*float(state.weights[layer]),phases.get(layer,"")])
	var contacts := PackedStringArray()
	for foot in proc.get("contacts",{}):
		var data: Dictionary = proc.contacts[foot]
		contacts.append("%s %.0f%%" % [foot,100.0*float(data.get("weight",0))])
	lines.append("接觸   " + ("、".join(contacts) if not contacts.is_empty() else "無鎖定"))
	_layers.text = "\n".join(lines)
	var metrics := PackedStringArray(["本幀 / 峰值   ·   關聯骨骼"])
	for key in LABELS:
		metrics.append("%s   %.1f / %.1f   %s" % [LABELS[key],observer.now.get(key,0),
			observer.peak.get(key,0),observer.worst_bone.get(key,"")])
	_metrics.text = "\n".join(metrics)


func save_report(path: String) -> bool:
	var file := FileAccess.open(path,FileAccess.WRITE)
	if not file:
		_status.text = "無法寫入檔案，錯誤 %d" % FileAccess.get_open_error()
		return false
	var report := observer.report()
	var toggles := {}
	for key in _features:
		toggles[key] = _features[key].button_pressed
	report.merge({"sequence":sequence.id, "replay_configuration":_configuration, "features":toggles,
		"engine":Engine.get_version_info().string, "procedural_seed":7129,"events":sequence.history,"model":avatar.model_path.get_file(),
		"fps_cap":Engine.max_fps, "inertial":_inertial.button_pressed,
		"recorded_bone":_recorded_role, "samples_t_deg_deg_per_s":_frames})
	file.store_string(JSON.stringify(report,"\t"))
	_status.text = "已儲存 " + path
	return true

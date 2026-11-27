extends Control

const MotionPanel = preload("res://playground/panels/MotionPanel.gd")
const ScreenAgentPanel = preload("res://playground/panels/ScreenAgentPanel.gd")
const QualityPanel = preload("res://playground/panels/QualityPanel.gd")
const ExpressionPanel = preload("res://playground/panels/ExpressionPanel.tscn")
const VIEWS := {"front": "正面・全身", "side": "側面", "back": "背面", "portrait": "上半身", "desktop": "桌寵視角"}

static var _replay_after_reload := {}

var _next_readout := 0.0


func _enter_tree() -> void:
	# Also allow Run Current Scene in the existing desktop editor project.
	var window := get_window()
	window.title = "Angela · Animation Playground"
	window.unresizable = false
	window.borderless = false
	window.transparent = false
	window.transparent_bg = false
	window.content_scale_mode = Window.CONTENT_SCALE_MODE_DISABLED
	var available := Vector2i(1152, 740)
	if DisplayServer.get_name() != "headless":
		available = DisplayServer.screen_get_usable_rect(window.current_screen).size
	window.min_size = Vector2i(760, 480).min(available)
	if window.size.x < 760 or window.size.y < 480:
		window.size = Vector2i(1152, 740).min(available)


func _ready() -> void:
	var avatar = %Avatar
	if avatar.model_path.is_empty():
		%Rig.text = "角色載入失敗"
		set_process(false)
		return
	%Rig.text = "%s   ·   %d 個骨骼" % [avatar.model_path.get_file(), avatar.model.skeleton.get_bone_count()]
	%Rig.tooltip_text = avatar.model_path
	var motion := MotionPanel.new()
	motion.name = "MotionPanel"
	var scroll := ScrollContainer.new()
	scroll.name = "Motions"
	scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	%Inspector.add_child(scroll)
	var margins := MarginContainer.new()
	margins.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	for side in ["top", "left", "bottom", "right"]:
		margins.add_theme_constant_override("margin_" + side, 14)
	scroll.add_child(margins)
	margins.add_child(motion)
	motion.bind(avatar)

	var face = ExpressionPanel.instantiate()
	%Inspector.add_child(face)
	face.bind(avatar)
	%Inspector.set_tab_title(0, "動作")
	%Inspector.set_tab_title(1, "表情")
	var quality := QualityPanel.new()
	quality.name = "QualityPanel"
	%Inspector.add_child(quality)
	quality.bind(avatar,%StageView)
	quality.replay_requested.connect(func(config):
		# Recreate the real Avatar to reset native spring state, clip arbitration and clocks.
		# The editor/standalone launcher both make this the current scene.
		if get_tree().current_scene == self:
			_replay_after_reload = config
			get_tree().reload_current_scene.call_deferred()
		else:
			quality.replay(config)
	)
	%Inspector.set_tab_title(2, "品質")
	var screen_agent := ScreenAgentPanel.new()
	screen_agent.name = "ScreenAgent"
	%Inspector.add_child(screen_agent)
	screen_agent.bind(avatar, %StageView)
	%Inspector.set_tab_title(3, "螢幕代理")
	if not _replay_after_reload.is_empty():
		%Inspector.current_tab = 2
		quality.replay.call_deferred(_replay_after_reload)
		_replay_after_reload = {}
	for id in VIEWS:
		%Views.add_item(VIEWS[id])
		%Views.set_item_metadata(%Views.item_count - 1, id)
	%Views.item_selected.connect(_change_view)
	%StageView.camera_adjusted.connect(_custom_view)
	%Grid.toggled.connect(%StageView.set_floor_visible)
	print("Animation Playground: ", %Rig.text)


func _change_view(index: int) -> void:
	var preset: String = %Views.get_item_metadata(index)
	%StageView.show_view(preset)
	%Grid.disabled = preset == "desktop"
	%Grid.tooltip_text = "桌寵視角使用正式視窗的取景與透明地面" if %Grid.disabled else ""


func _custom_view() -> void:
	%Views.select(-1)
	%Views.text = "自由視角"
	%Grid.disabled = false
	%Grid.tooltip_text = ""


func _process(delta: float) -> void:
	_next_readout -= delta
	if _next_readout <= 0:
		%Fps.text = "%d FPS" % Engine.get_frames_per_second()
		_next_readout = 0.5

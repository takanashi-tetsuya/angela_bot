extends Control

const VoiceOutput := preload("res://scripts/VoiceControls.gd")
const RESULT_LABELS := {"ok": "已完成", "denied": "已拒絕", "error": "操作失敗"}
const MAX_HISTORY_ENTRIES := 32
# Without the KWin bridge a walk is only the animation, played in place for a moment.
const WALK_IN_PLACE_SECONDS := 3.0

@onready var _client = $EventClient
@onready var _composer: LineEdit = $ChatBubble/Layout/Composer/Input
@onready var _send: Button = $ChatBubble/Layout/Composer/Send
@onready var _message: RichTextLabel = $ChatBubble/Layout/Message
@onready var _feedback: RichTextLabel = $ChatBubble/Layout/Feedback
@onready var _approval: ConfirmationDialog = $ApprovalDialog

var _approvals: Array[Dictionary] = []
var _history := PackedStringArray()
var _walk_requested := false
var _chat_state := "idle"
var _chat_before_debug := false
# Local touch reactions (tap, drag); the server does not direct them.
var _performance = preload("res://scripts/AutonomyPerformance.gd").new()


func _ready() -> void:
	_performance.name = "AutonomyPerformance"
	add_child(_performance)
	_performance.setup($Avatar, $DesktopMotion, _client)
	$DesktopMotion.dragging_changed.connect($DragHandle.set_native_drag)
	$DragHandle.dragging_changed.connect(func(active: bool):
		if active:
			_performance.touch("drag", _chat_state in ["working", "thinking"])
		_refresh_motion())
	$DragHandle.clicked.connect(_on_avatar_clicked)
	$MotionDebugPanel.attach($Avatar)
	$MotionDebugPanel.visibility_changed.connect(_on_debug_visibility)
	var experiment := VoiceOutput.input_experiment_enabled()
	var voice = (load("res://scenes/ExperimentalVoiceControls.tscn") if experiment
			else preload("res://scenes/VoiceControls.tscn")).instantiate()
	var layout := $ChatBubble/Layout
	layout.add_child(voice)
	layout.move_child(voice, layout.get_node("Composer").get_index())
	voice.get_node("Playback").caption_changed.connect($SpeechCaption.display)
	voice.setup(_client, $Avatar)
	if experiment:
		var dock = load("res://scenes/ExperimentalMicrophoneDock.tscn").instantiate()
		$StatusDock.add_child(dock)
		dock.get_node("MicrophoneSlot/Microphone").attach(voice, $ChatBubble, dock.get_node("VoiceNotice"))
		voice.transcribed.connect(func(text: String): _add_message("你　" + text))
	voice.feedback.connect(_show_feedback)
	get_window().title = "Angela"
	get_viewport().transparent_bg = get_window().transparent
	$DesktopMotion.walking_changed.connect($Avatar.set_window_walking)
	$DesktopMotion.walk_progress.connect($Avatar.confirm_window_step)
	$Avatar.speaking_changed.connect(_refresh_motion)
	_composer.text_changed.connect(func(_text): _refresh_motion())
	_composer.focus_entered.connect(_refresh_motion)
	_composer.focus_exited.connect(_refresh_motion)
	_client.received.connect(_on_event)
	_client.availability_changed.connect(_on_availability)
	_send.pressed.connect(func(): _send_chat(_composer.text))
	_composer.text_submitted.connect(_send_chat)
	$ChatBubble/Layout/Header/Close.pressed.connect($ChatBubble.hide)
	$ChatBubble/Layout/Header/Quit.pressed.connect($QuitDialog.popup_centered)
	$QuitDialog.confirmed.connect(get_tree().quit)
	_approval.confirmed.connect(_resolve_approval.bind(true))
	_approval.canceled.connect(_resolve_approval.bind(false))


func _input(event: InputEvent) -> void:
	var toggle: bool = event is InputEventKey and event.pressed and not event.echo and event.keycode == KEY_F3
	if not toggle and not event.is_action_pressed("ui_cancel"):
		return
	if _approval.visible or $QuitDialog.visible or $MotionDebugPanel.popup_visible():
		return
	if toggle:
		$MotionDebugPanel.visible = not $MotionDebugPanel.visible
	elif $MotionDebugPanel.visible:
		$MotionDebugPanel.hide()
	elif $ChatBubble.visible:
		$ChatBubble.hide()
	else:
		return
	get_viewport().set_input_as_handled()


func _on_avatar_clicked() -> void:
	_performance.touch("tap", _chat_state in ["working", "thinking"])
	if $MotionDebugPanel.visible:
		$MotionDebugPanel.hide()
		$ChatBubble.show()
	else:
		$ChatBubble.visible = not $ChatBubble.visible


func _on_debug_visibility() -> void:
	if $MotionDebugPanel.visible:
		_chat_before_debug = $ChatBubble.visible
		$ChatBubble.hide()
	else:
		$ChatBubble.visible = _chat_before_debug
	_refresh_motion()


func _send_chat(text: String) -> void:
	var trimmed := text.strip_edges()
	if trimmed.is_empty():
		return
	if _client.send_event("chat.send", {"text": trimmed}):
		_composer.clear()
		_add_message("你　" + trimmed)


func _add_message(text: String) -> void:
	_history.append(text)
	if _history.size() > MAX_HISTORY_ENTRIES:
		_history.remove_at(0)
	_message.text = "\n\n".join(_history)


func _show_feedback(text: String) -> void:
	_feedback.text = text
	_feedback.show()


func _on_availability(available: bool) -> void:
	var status := "離線"
	if available:
		status = "離線示範" if OS.get_environment("ANGELA_DESKTOP_DEMO") == "1" else "已連線"
	$ChatBubble/Layout/Header/Status.text = status
	_composer.editable = available
	_send.disabled = not available
	if not available:
		_approvals.clear()
		_approval.hide()
		_walk_requested = false
		_chat_state = "idle"
		$Avatar.reset_activity()
		_refresh_motion()


func _on_event(kind: String, data: Dictionary) -> void:
	match kind:
		"chat.reply":
			if data.get("text") is String:
				_add_message("Angela　" + data.text)
				$Avatar.handle_event(kind, data)
		"avatar.action":
			var action: String = data.get("action", "")
			if action == "walk":
				_walk_requested = true
				_refresh_motion()
				return
			$Avatar.handle_event(kind, data)
		"avatar.state", "avatar.emotion", "speech.start", "speech.end":
			if kind == "avatar.state":
				_chat_state = data.get("state", "idle")
			$Avatar.handle_event(kind, data)
			_refresh_motion()
		"avatar.behavior":
			$Avatar.handle_event(kind, data)
		"tool.approval_requested":
			_queue_approval(data)
		"tool.result":
			if data.get("status") is String and data.get("output") is String:
				var code: String = " · 退出碼 %d" % data.exit_code if data.get("exit_code") is int or data.get("exit_code") is float else ""
				_show_feedback("%s %s%s\n%s" % [data.get("level", ""), RESULT_LABELS.get(data.status, data.status), code, data.output])
		"error":
			if data.get("message") is String:
				_show_feedback(data.message)


func _queue_approval(data: Dictionary) -> void:
	if not data.get("request_id") is String or data.request_id.is_empty():
		return
	if not data.get("name") is String or not data.get("argv") is Array:
		return
	for argument: Variant in data.argv:
		if not argument is String:
			return
	for pending in _approvals:
		if pending.request_id == data.request_id:
			return
	_approvals.append(data)
	_refresh_motion()
	if _approvals.size() == 1:
		_show_approval()


func _show_approval() -> void:
	if _approvals.is_empty():
		return
	$QuitDialog.hide()
	var request := _approvals[0]
	_approval.dialog_text = ""
	var details: TextEdit = _approval.get_node("Details")
	details.text = "%s　%s\n%s" % [request.get("level", "L2"), request.name, JSON.stringify(request.argv, "  ")]
	details.scroll_vertical = 0
	_approval.popup_centered()


func _resolve_approval(approved: bool) -> void:
	if _approvals.is_empty():
		return
	var request: Dictionary = _approvals.pop_front()
	_client.send_event("tool.approval", {"request_id": request.request_id, "approved": approved})
	call_deferred("_show_approval")
	_refresh_motion()


func _refresh_motion() -> void:
	var editing := _composer.has_focus() and not _composer.text.is_empty()
	var available: bool = _approvals.is_empty() and not editing and not $MotionDebugPanel.visible and not $DragHandle.dragging
	var idle: bool = $Avatar.state == "idle" and not $Avatar.face.speaking
	_performance.set_available(available and idle)
	$DesktopMotion.set_available(available)
	if _walk_requested and idle and available:
		_walk_requested = false
		if not $DesktopMotion.request_walk():
			_walk_in_place()


func _walk_in_place() -> void:
	$Avatar.set_action("walk")
	get_tree().create_timer(WALK_IN_PLACE_SECONDS).timeout.connect(func():
		if $Avatar.target_action() == "walk":
			$Avatar.set_action("idle"))

extends Control

const VoiceOutput := preload("res://scripts/VoiceControls.gd")
const TOOLS := ["system_name", "utc_time", "read_file", "run_tests", "write_file", "fetch_url"]
const TOOL_LABELS := ["系統名稱", "UTC 時間", "讀取工作檔案", "執行開發測試", "寫入工作檔案…", "讀取開發文件…"]
const RESULT_LABELS := {"ok": "已完成", "denied": "已拒絕", "error": "操作失敗"}
const MAX_HISTORY_ENTRIES := 32

@onready var _client = $EventClient
@onready var _composer: LineEdit = $ChatBubble/Layout/Composer/Input
@onready var _send: Button = $ChatBubble/Layout/Composer/Send
@onready var _tools: MenuButton = $ChatBubble/Layout/Header/Tools
@onready var _message: RichTextLabel = $ChatBubble/Layout/Message
@onready var _feedback: RichTextLabel = $ChatBubble/Layout/Feedback
@onready var _approval: ConfirmationDialog = $ApprovalDialog

var _approvals: Array[Dictionary] = []
var _history := PackedStringArray()
var _append_to_reply := false
var _walk_requested := false
var _agent_activities := {}
var _chat_state := "idle"
var _chat_before_debug := false
var _performance = preload("res://scripts/AutonomyPerformance.gd").new()
var _perception_controls := preload("res://scripts/PerceptionControls.gd").new()
var _autonomy_controls := preload("res://scripts/AutonomyControls.gd").new()
var _shared_board := preload("res://scripts/SharedBoard.gd").new()
var _board_menu_index := -1


func _ready() -> void:
	_performance.name = "AutonomyPerformance"
	add_child(_performance)
	_performance.setup($Avatar, $DesktopMotion, _client)
	$DesktopMotion.dragging_changed.connect($DragHandle.set_native_drag)
	$DragHandle.dragging_changed.connect(func(active: bool):
		if active:
			_performance.touch("drag", _chat_state in ["working", "thinking"] or not _agent_activities.is_empty())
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
		voice.transcribed.connect(func(text: String):
			_add_message("你　" + text)
			_append_to_reply = false)
	add_child(_autonomy_controls)
	_autonomy_controls.attach(self, _client, voice)
	add_child(_perception_controls)
	_perception_controls.attach(self, _client)
	_perception_controls.visibility_changed.connect(_autonomy_controls._sync_presence)
	add_child(_shared_board)
	_shared_board.attach(_client)
	_shared_board.visibility_changed.connect(_autonomy_controls._sync_presence)
	voice.feedback.connect(_show_feedback)
	$ToolArguments.submitted.connect(func(name: String, arguments: Dictionary):
		_client.send_event("tool.request", {"name": name, "arguments": arguments}))
	$ToolArguments.visibility_changed.connect(_refresh_motion)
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
	for label: String in TOOL_LABELS:
		_tools.get_popup().add_item(label)
	_tools.get_popup().id_pressed.connect(_request_tool)
	$ChatBubble/Layout/Header/Close.pressed.connect($ChatBubble.hide)
	_approval.confirmed.connect(_resolve_approval.bind(true))
	_approval.canceled.connect(_resolve_approval.bind(false))


func _input(event: InputEvent) -> void:
	var toggle: bool = event is InputEventKey and event.pressed and not event.echo and event.keycode == KEY_F3
	if not toggle and not event.is_action_pressed("ui_cancel"):
		return
	if _approval.visible or $ToolArguments.visible or _shared_board.visible or _autonomy_controls.visible or _perception_controls.visible or _tools.get_popup().visible or $MotionDebugPanel.popup_visible():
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
	_performance.touch("tap", _chat_state in ["working", "thinking"] or not _agent_activities.is_empty())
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
	_autonomy_controls.typed_message(trimmed)
	if _client.send_event("chat.send", {"text": trimmed}):
		_composer.clear()
		_add_message("你　" + trimmed)
		_append_to_reply = false


func _add_message(text: String) -> void:
	_history.append(text)
	if _history.size() > MAX_HISTORY_ENTRIES:
		_history.remove_at(0)
	_message.text = "\n\n".join(_history)


func _add_reply(text: String) -> void:
	if _append_to_reply:
		_history[-1] += text
		_message.text = "\n\n".join(_history)
	else:
		_add_message("Angela　" + text)
		_append_to_reply = true


func _show_feedback(text: String) -> void:
	_feedback.text = text
	_feedback.show()


func _request_tool(index: int) -> void:
	if _board_menu_index >= 0 and index == _board_menu_index:
		_shared_board.open_board()
		return
	if index < 0 or index >= TOOLS.size():
		return
	if index < 2:
		_client.send_event("tool.request", {"name": TOOLS[index]})
	else:
		$ToolArguments.edit(TOOLS[index])


func _on_availability(available: bool) -> void:
	var status := "離線"
	if available:
		status = "離線示範" if OS.get_environment("ANGELA_DESKTOP_DEMO") == "1" else "已連線"
	$ChatBubble/Layout/Header/Status.text = status
	_composer.editable = available
	_send.disabled = not available
	_tools.disabled = not available
	if not available:
		if _board_menu_index >= 0:
			_tools.get_popup().remove_item(_board_menu_index)
			_board_menu_index = -1
		$ToolArguments.hide()
		_approvals.clear()
		_approval.hide()
		_append_to_reply = false
		_walk_requested = false
		_agent_activities.clear()
		_chat_state = "idle"
		$Avatar.reset_activity()
		_refresh_motion()


func _on_event(kind: String, data: Dictionary) -> void:
	match kind:
		"mind.supported":
			if _board_menu_index < 0:
				_board_menu_index = _tools.get_popup().item_count
				_tools.get_popup().add_item("共享展牆…", _board_menu_index)
		"autonomy.perform":
			_performance.perform(data)
		"autonomy.skill":
			_performance.perform(data, true)
		"autonomy.cancel":
			_performance.cancel(data.get("id", ""))
		"chat.reply":
			if data.get("text") is String:
				_add_reply(data.text)
				$Avatar.handle_event(kind, data)
		"avatar.action":
			var action: String = data.get("action", "")
			if action == "walk" and $DesktopMotion.is_enabled():
				_walk_requested = true
				_refresh_motion()
				return
			$Avatar.handle_event(kind, data)
			if action == "idle" and _chat_state == "idle" and not _agent_activities.is_empty():
				_apply_agent_activity()
		"avatar.state", "avatar.emotion", "speech.start", "speech.end":
			if kind == "avatar.state":
				_chat_state = data.get("state", "idle")
			$Avatar.handle_event(kind, data)
			if _chat_state == "idle" and not _agent_activities.is_empty():
				_apply_agent_activity()
			_refresh_motion()
		"avatar.behavior":
			$Avatar.handle_event(kind, data)
		"agent.idle", "agent.planning", "agent.researching", "agent.working", "agent.awaiting_approval", "agent.task_completed", "agent.task_failed":
			_on_agent_event(kind, data)
		"agent.control_result":
			_show_feedback(data.get("message", ""))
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
	var request := _approvals[0]
	_approval.dialog_text = ""
	var details: TextEdit = _approval.get_node("Details")
	details.text = "%s　%s\n%s" % [request.get("level", "L2"), request.name, JSON.stringify(request.argv, "  ")]
	if request.has("task_id"):
		details.text = "自主任務 %s\n%s" % [request.task_id, details.text]
	details.scroll_vertical = 0
	_approval.popup_centered()


func _resolve_approval(approved: bool) -> void:
	if _approvals.is_empty():
		return
	var request: Dictionary = _approvals.pop_front()
	if request.has("task_id"):
		_client.send_event("agent.approval", {"task_id": request.task_id, "execution_id": request.execution_id,
			"request_id": request.request_id, "approved": approved})
	else:
		_client.send_event("tool.approval", {"request_id": request.request_id, "approved": approved})
	call_deferred("_show_approval")
	_refresh_motion()


func _on_agent_event(kind: String, data: Dictionary) -> void:
	var task_id: String = data.get("task_id", "")
	if task_id.is_empty():
		return
	var activity: String = {"agent.planning":"thinking", "agent.researching":"thinking", "agent.working":"working"}.get(kind, "")
	if activity.is_empty():
		_agent_activities.erase(task_id)
	else:
		_agent_activities[task_id] = activity
	if kind == "agent.awaiting_approval" and data.get("preview") is Dictionary:
		var preview: Dictionary = data.preview.duplicate()
		preview["task_id"] = task_id
		preview["execution_id"] = data.execution_id
		_queue_approval(preview)
	else:
		var showing: bool = not _approvals.is_empty() and _approvals[0].get("task_id") == task_id
		_approvals.assign(_approvals.filter(func(item): return item.get("task_id") != task_id))
		if showing:
			_approval.hide()
			call_deferred("_show_approval")
	if data.get("notify", false):
		_show_feedback("任務 %s　%s" % [task_id.left(8), data.get("message", "")])
	if _chat_state == "idle":
		_apply_agent_activity()
	_refresh_motion()
	var sequence := int(data.get("sequence", 0))
	if sequence > 0:
		_client.send_event("agent.ack", {"sequence": sequence})


func _apply_agent_activity() -> void:
	var activity := "idle"
	if _agent_activities.values().has("working"):
		activity = "working"
	elif not _agent_activities.is_empty():
		activity = "thinking"
	$Avatar.handle_event("avatar.state", {"state": activity})


func _refresh_motion() -> void:
	var editing := _composer.has_focus() and not _composer.text.is_empty()
	var available: bool = _approvals.is_empty() and not editing and not $ToolArguments.visible and not $MotionDebugPanel.visible and not $DragHandle.dragging
	var idle: bool = $Avatar.state == "idle" and not $Avatar.face.speaking
	_performance.set_available(available and idle and _agent_activities.is_empty())
	$DesktopMotion.set_available(available)
	if _walk_requested and idle and available:
		_walk_requested = false
		if not $DesktopMotion.request_walk():
			$Avatar.set_action("walk")

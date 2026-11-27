extends SceneTree

class Peer extends Node:
	signal received(kind: String, data: Dictionary)
	signal availability_changed(connected: bool)
	var autonomy_available := true
	var sent := []
	func send_event(kind: String, payload: Dictionary) -> bool:
		sent.append([kind,payload.duplicate(true)])
		return true

func _initialize() -> void:
	call_deferred("_run")

func _run() -> void:
	var host := Control.new()
	var chat := VBoxContainer.new()
	chat.name = "ChatBubble"
	var layout := VBoxContainer.new()
	layout.name = "Layout"
	var header := HBoxContainer.new()
	header.name = "Header"
	var dock := VBoxContainer.new()
	dock.name = "StatusDock"
	host.add_child(chat)
	chat.add_child(layout)
	layout.add_child(header)
	header.add_child(Button.new())
	host.add_child(dock)
	root.add_child(host)
	var client := Peer.new()
	var panel := preload("res://scripts/PerceptionControls.gd").new()
	host.add_child(client)
	host.add_child(panel)
	panel.attach(host, client)
	assert(client.sent.is_empty() and panel._open.disabled)
	client.received.emit("autonomy.perception.status", {"state":"off","detail":""})
	assert(not panel._open.disabled and not panel._indicator.visible)
	panel._open.pressed.emit()
	assert(panel.visible and client.sent.is_empty())
	panel._coords[0].value = 60
	panel._coords[2].value = 55
	panel._start.pressed.emit()
	assert(client.sent.is_empty())
	panel._coords[0].value = 25
	panel._coords[1].value = 20
	panel._coords[2].value = 75
	panel._coords[3].value = 90
	panel._excluded.text = "org.example.*, org.example.*"
	panel._source.select(1)
	panel._start.pressed.emit()
	assert(client.sent.is_empty())
	panel._source.select(0)
	panel._start.pressed.emit()
	var request: Dictionary = client.sent.back()[1]
	assert(request.source == "window" and request.operation == "start")
	assert(request.excluded_apps == ["org.example.*"] and request.region == [.25,.2,.5,.7])
	panel.hide()
	chat.hide()
	client.received.emit("autonomy.perception.status", {"state":"active","detail":"動作測試"})
	assert(panel._indicator.is_visible_in_tree() and "動作測試" in panel._state.text)
	panel._indicator.pressed.emit()
	panel._coords[0].value = 100 # Invalid edits cannot block revocation.
	panel._pause.pressed.emit()
	assert(client.sent.back()[1].operation == "pause" and client.sent.back()[1].region == request.region)
	client.received.emit("autonomy.perception.status", {"state":"paused","detail":""})
	assert(not panel._indicator.visible)
	panel._revoke.pressed.emit()
	assert(client.sent.back()[1].operation == "revoke")
	client.received.emit("autonomy.perception.status", {"state":"revoked","detail":""})
	assert(panel._scope.text.is_empty() and not panel._active)
	client.availability_changed.emit(false)
	assert(not panel.visible and panel._open.disabled)
	var saved := {"source":"window","region":[0.123456,0.2,0.341234,0.5],"excluded_apps":["private.*"]}
	var previous: int = client.sent.size()
	client.received.emit("autonomy.perception.status", {"state":"off","detail":"","scope":saved})
	assert(client.sent.size() == previous and not panel._indicator.visible and panel._source.get_selected_metadata() == "window")
	assert(is_equal_approx(panel._coords[0].value, 12.3) and is_equal_approx(panel._coords[2].value, 46.5))
	assert(panel._excluded.text == "private.*" and "private.*" in panel._scope.text)
	panel._start.pressed.emit()
	assert(client.sent.back()[1].region == saved.region)
	print("Opt-in screen scope, pause, revoke and visible indicator passed")
	quit()

extends Node
## One JSON event per authenticated, local WebSocket text message.

signal received(kind: String, payload: Dictionary)
signal availability_changed(available: bool)
signal autonomy_availability_changed(available: bool)

const DEFAULT_PORT := 41321
const MAX_MESSAGE_BYTES := 512 * 1024
const RETRY_MSEC := 1000
const HANDSHAKE_TIMEOUT_MSEC := 5000

var authenticated := false
var autonomy_available := false
var speech_status_available := false
var _port := DEFAULT_PORT
var _token := ""
var _peer: WebSocketPeer
var _hello_sent := false
var _deadline := 0
var _retry_at := 0


func _ready() -> void:
	_token = OS.get_environment("ANGELA_DESKTOP_TOKEN")
	var port_text := OS.get_environment("ANGELA_DESKTOP_PORT")
	if not port_text.is_empty():
		_port = port_text.to_int() if port_text.is_valid_int() else 0
	if _token.is_empty() or _port < 1 or _port > 65535:
		set_process(false)


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if _peer == null:
		if now < _retry_at:
			return
		_peer = WebSocketPeer.new()
		var features := "X-Angela-Features: avatar.behavior, speech.performance, voice.segment.v1, autonomy.v1, autonomy.speech-status.v1, mind.board.v1"
		if preload("res://scripts/VoiceControls.gd").input_experiment_enabled():
			features += ", voice.live.v2"
		_peer.handshake_headers = PackedStringArray([features])
		_peer.inbound_buffer_size = 2 * MAX_MESSAGE_BYTES
		_peer.outbound_buffer_size = 2 * MAX_MESSAGE_BYTES
		_deadline = now + HANDSHAKE_TIMEOUT_MSEC
		if _peer.connect_to_url("ws://127.0.0.1:%d/" % _port) != OK:
			_disconnect()
			return
	_peer.poll()
	if not authenticated and now >= _deadline:
		_disconnect()
		return
	match _peer.get_ready_state():
		WebSocketPeer.STATE_OPEN:
			if not _hello_sent:
				_hello_sent = _write("session.hello", {"token": _token})
			while _peer != null and _peer.get_available_packet_count() > 0:
				var packet := _peer.get_packet()
				if not _peer.was_string_packet() or packet.size() > MAX_MESSAGE_BYTES:
					_disconnect()
					return
				if not _dispatch(JSON.parse_string(packet.get_string_from_utf8())):
					_disconnect()
					return
		WebSocketPeer.STATE_CLOSED:
			_disconnect()


func send_event(kind: String, payload: Dictionary) -> bool:
	return authenticated and _write(kind, payload)


func _write(kind: String, payload: Dictionary) -> bool:
	var message := JSON.stringify({"type": kind, "payload": payload})
	if message.to_utf8_buffer().size() > MAX_MESSAGE_BYTES:
		return false
	if _peer.send_text(message) != OK:
		_disconnect()
		return false
	return true


func _dispatch(packet: Variant) -> bool:
	if not packet is Dictionary or packet.size() != 2 or not packet.get("type") is String or not packet.get("payload") is Dictionary:
		return false
	if not authenticated:
		if packet.type != "session.ready" or not packet.payload.is_empty():
			return false
		authenticated = true
		availability_changed.emit(true)
	else:
		if packet.type == "autonomy.supported" and not autonomy_available:
			speech_status_available = packet.payload.get("speech_status") == true
			autonomy_available = true
			autonomy_availability_changed.emit(true)
		if packet.type.begins_with("autonomy.") and not autonomy_available:
			return true
		received.emit(packet.type, packet.payload)
	return true


func _disconnect() -> void:
	if _peer != null:
		_peer.close()
	_peer = null
	_hello_sent = false
	_retry_at = Time.get_ticks_msec() + RETRY_MSEC
	if autonomy_available:
		autonomy_available = false
		speech_status_available = false
		autonomy_availability_changed.emit(false)
	if authenticated:
		authenticated = false
		availability_changed.emit(false)

extends Node
## The desktop speaks authenticated JSON Lines to the local core.

signal received(kind: String, payload: Dictionary)
signal availability_changed(available: bool)

const HOST := "127.0.0.1"
const DEFAULT_PORT := 41321
const MAX_FRAME_BYTES := 65536
const RETRY_MSEC := 1000
const HANDSHAKE_TIMEOUT_MSEC := 5000

var authenticated := false
var _port := DEFAULT_PORT
var _token := ""
var _peer: StreamPeerTCP
var _hello_sent := false
var _deadline := 0
var _retry_at := 0
var _buffer := PackedByteArray()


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
		_peer = StreamPeerTCP.new()
		_deadline = now + HANDSHAKE_TIMEOUT_MSEC
		if _peer.connect_to_host(HOST, _port) != OK:
			_disconnect()
			return
	if _peer.poll() != OK or (not authenticated and now >= _deadline):
		_disconnect()
		return
	match _peer.get_status():
		StreamPeerTCP.STATUS_CONNECTED:
			if not _hello_sent:
				_hello_sent = _write("session.hello", {"token": _token})
			if _hello_sent:
				_read_frames()
		StreamPeerTCP.STATUS_NONE, StreamPeerTCP.STATUS_ERROR:
			_disconnect()


func send_event(kind: String, payload: Dictionary) -> bool:
	return authenticated and _write(kind, payload)


func _write(kind: String, payload: Dictionary) -> bool:
	var bytes := JSON.stringify({"type": kind, "payload": payload}).to_utf8_buffer()
	if bytes.size() + 1 > MAX_FRAME_BYTES:
		return false
	bytes.append(10)
	if _peer.put_data(bytes) != OK:
		_disconnect()
		return false
	return true


func _read_frames() -> void:
	var count := mini(_peer.get_available_bytes(), MAX_FRAME_BYTES + 1)
	if count == 0:
		return
	var read := _peer.get_data(count)
	if read[0] != OK:
		_disconnect()
		return
	_buffer.append_array(read[1])
	var end := _buffer.find(10)
	while end >= 0:
		if end + 1 > MAX_FRAME_BYTES:
			_disconnect()
			return
		var packet := JSON.new()
		var result := packet.parse(_buffer.slice(0, end).get_string_from_utf8())
		_buffer = _buffer.slice(end + 1)
		if result != OK or not _dispatch(packet.data):
			_disconnect()
			return
		end = _buffer.find(10)
	if _buffer.size() >= MAX_FRAME_BYTES:
		_disconnect()


func _dispatch(packet: Variant) -> bool:
	if not packet is Dictionary or not packet.get("type") is String or not packet.get("payload") is Dictionary:
		return false
	if not authenticated:
		if packet.type != "session.ready":
			return false
		authenticated = true
		availability_changed.emit(true)
	else:
		received.emit(packet.type, packet.payload)
	return true


func _disconnect() -> void:
	if _peer != null:
		_peer.disconnect_from_host()
	_peer = null
	_hello_sent = false
	_buffer.clear()
	_retry_at = Time.get_ticks_msec() + RETRY_MSEC
	if authenticated:
		authenticated = false
		availability_changed.emit(false)

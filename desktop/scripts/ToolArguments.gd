extends ConfirmationDialog
## Collect typed inputs; only the gateway chooses a program or grants permission.

signal submitted(tool: String, arguments: Dictionary)

var _tool := ""
var _path := LineEdit.new()
var _content := TextEdit.new()
var _dependencies := LineEdit.new()

const TITLES := {
	"read_file": "讀取授權工作檔案",
	"write_file": "準備寫入內容",
	"run_tests": "在沙盒執行測試",
	"fetch_url": "讀取 Python 或 Godot 官方文件"
}

func _ready() -> void:
	var fields := VBoxContainer.new()
	fields.custom_minimum_size = Vector2(260, 64)
	add_child(fields)
	fields.add_child(_path)
	_dependencies.placeholder_text = "其他 .py 檔，以逗號分隔（選填）"
	fields.add_child(_dependencies)
	_content.placeholder_text = "完整的新內容"
	_content.custom_minimum_size.y = 76
	fields.add_child(_content)
	confirmed.connect(_submit)

func edit(tool: String) -> void:
	_tool = tool
	title = TITLES[tool]
	_path.clear()
	_content.clear()
	_dependencies.clear()
	_path.placeholder_text = "官方文件 HTTPS 網址" if tool == "fetch_url" else "工作目錄中的相對檔名"
	if tool == "fetch_url":
		_path.text = "https://docs.python.org/3/library/unittest.html"
	_content.visible = tool == "write_file"
	_dependencies.visible = tool == "run_tests"
	get_ok_button().text = "預覽" if tool in ["write_file", "fetch_url"] else "執行"
	popup_centered(Vector2i(300, 210))
	_path.grab_focus()
	if tool == "fetch_url":
		_path.select_all()

func _submit() -> void:
	if _tool == "fetch_url":
		submitted.emit(_tool, {"url": _path.text.strip_edges()})
		return
	var args := {"path": _path.text.strip_edges()}
	if _tool == "write_file":
		args["content"] = _content.text
	elif _tool == "run_tests":
		var paths: Array[String] = []
		for value in _dependencies.text.split(",", false):
			paths.append(value.strip_edges())
		args["files"] = paths
	submitted.emit(_tool, args)

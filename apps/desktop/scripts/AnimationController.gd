extends AnimationPlayer


func _ready() -> void:
	animation_finished.connect(_on_finished)
	play("idle")


func change_animation(value: String) -> void:
	if value in ["idle", "talk", "wave"] and (value != current_animation or value == "wave"):
		play(value)


func _on_finished(value: StringName) -> void:
	if value == &"wave":
		play("idle")

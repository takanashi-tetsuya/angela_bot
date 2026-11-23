extends Node2D
## Pixel features drawn on the original neutral sprite.

const INK := Color("#463a44")
const FACE := Color("#f9ddb0")
const TONGUE := Color("#d78184")
const TINTS := {"neutral": Color.WHITE, "happy": Color("#ffe4bd"), "thinking": Color("#d5eaf9"), "sad": Color("#bec9e5")}

var expression := "neutral"
var mouth_open := 0.0
var speech_motion := 0.0:
	set(value):
		speech_motion = value
		queue_redraw()
var _custom_sprite: Sprite2D


func use_custom_sprite(sprite: Sprite2D) -> void:
	_custom_sprite = sprite
	queue_redraw()


func change_expression(value: String) -> void:
	if value in ["neutral", "happy", "thinking", "sad"]:
		expression = value
		if _custom_sprite:
			_custom_sprite.modulate = TINTS[value]
		queue_redraw()


func set_mouth_open(amount: float) -> void:
	mouth_open = amount
	queue_redraw()


func _draw() -> void:
	if _custom_sprite:
		return
	# Coordinates are in the sprite's source pixels, from its top-left corner.
	if expression == "happy":
		for x: int in [9, 19]:
			draw_rect(Rect2(x, 12, 3, 3), FACE)
			draw_rect(Rect2(x, 13, 3, 1), INK)
			draw_rect(Rect2(x + 1, 12, 1, 1), INK)
	elif expression == "thinking":
		draw_rect(Rect2(9, 10, 3, 1), INK)
		draw_rect(Rect2(20, 9, 2, 1), INK)
	elif expression == "sad":
		draw_line(Vector2(8, 12), Vector2(12, 10), INK, 1)
		draw_line(Vector2(19, 10), Vector2(23, 12), INK, 1)
	var openness := maxf(mouth_open, speech_motion)
	if openness > 0.0:
		var height := ceilf(3 * openness)
		draw_rect(Rect2(14, 15, 3, height), INK)
		if height >= 2:
			draw_rect(Rect2(15, 14 + height, 1, 1), TONGUE)

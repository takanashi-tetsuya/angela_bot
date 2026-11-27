shader_type spatial;
render_mode cull_front, unshaded, blend_add, depth_draw_never;
uniform sampler2D paint : source_color, hint_default_white;
uniform float lamp = 0.0;
void vertex() {
	VERTEX += NORMAL * (0.014 * lamp);
}
void fragment() {
	ALBEDO = texture(paint, UV).rgb;
	ALPHA = lamp * 0.24;
}

shader_type spatial;
render_mode cull_front, unshaded;
uniform vec4 ink : source_color;
uniform float edge_width = 0.0;
void vertex() {
	VERTEX += NORMAL * edge_width;
}
void fragment() {
	ALBEDO = ink.rgb;
}

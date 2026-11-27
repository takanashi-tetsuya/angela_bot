shader_type spatial;
render_mode cull_disabled, shadows_disabled, specular_disabled;
uniform sampler2D albedo_map : source_color, hint_default_white, filter_linear_mipmap_anisotropic;
uniform sampler2D sphere_map : source_color, hint_default_white, filter_linear;
uniform vec4 tint : source_color = vec4(1.0);
uniform vec3 highlight = vec3(0.0);
uniform float shininess = 20.0;
uniform float skin_matte = 0.0;
uniform float lamp = 0.0;

void fragment() {
	vec4 pixel = texture(albedo_map, UV) * tint;
	if (pixel.a < 0.18) discard;
	vec3 n = normalize(NORMAL);
	vec2 sphere_uv = vec2(0.5 + 0.5*n.x, 0.5 - 0.5*n.y);
	vec3 paint = pixel.rgb * texture(sphere_map, sphere_uv).rgb;
	vec3 light_dir = normalize(vec3(-0.4, 0.6, 0.85));
	float shade = 0.72 + 0.28*smoothstep(-0.15, 0.35, dot(n,light_dir));
	float spec = pow(max(0.0,dot(n,normalize(light_dir+VIEW))), max(shininess,1.0));
	ALBEDO = vec3(0.0);
	vec3 lit = paint * shade + highlight * spec * 0.12 * (1.0 - skin_matte);
	vec3 glow = paint * 5.8;
	if (OUTPUT_IS_SRGB) {
		// Preserve the lamp texture's hue in the desktop's LDR framebuffer.
		float peak = max(max(paint.r, paint.g), max(paint.b, 0.001));
		glow = mix(paint / peak, vec3(1.0), 0.48);
	}
	EMISSION = mix(lit, glow, lamp);
	// TRANSPARENCY
}

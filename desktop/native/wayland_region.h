#pragma once

#include <cstdint>

struct wl_display;
struct wl_surface;

// The display and surface belong to Godot. Only extension-created proxies are destroyed.
bool update_region(wl_display *display, wl_surface *surface, const uint8_t *rgba,
                   int pixel_width, int pixel_height, int width, int height);
void release_region();

#include "wayland_region.h"

#include <algorithm>
#include <cstring>
#include <vector>
#include <wayland-client.h>

namespace {
wl_event_queue *queue = nullptr;
wl_compositor *compositor = nullptr;
wl_surface *last_surface = nullptr;

struct Rectangle {
    int x, y, width, height;
    bool operator==(const Rectangle &b) const {
        return x == b.x && y == b.y && width == b.width && height == b.height;
    }
};
std::vector<Rectangle> previous, current;

void on_global(void *, wl_registry *registry, uint32_t name, const char *interface, uint32_t) {
    if (!compositor && std::strcmp(interface, wl_compositor_interface.name) == 0) {
        compositor = static_cast<wl_compositor *>(wl_registry_bind(registry, name, &wl_compositor_interface, 1));
    }
}
void on_remove(void *, wl_registry *, uint32_t) {}
const wl_registry_listener listener = {on_global, on_remove};

bool bind_compositor(wl_display *display) {
    // A private queue avoids dispatching engine callbacks from our main-thread roundtrip.
    queue = wl_display_create_queue(display);
    if (!queue) return false;
    auto *wrapper = static_cast<wl_display *>(wl_proxy_create_wrapper(display));
    if (!wrapper) return false;
    wl_proxy_set_queue(reinterpret_cast<wl_proxy *>(wrapper), queue);
    auto *registry = wl_display_get_registry(wrapper);
    wl_proxy_wrapper_destroy(wrapper);
    if (!registry) return false;
    wl_registry_add_listener(registry, &listener, nullptr);
    const int status = wl_display_roundtrip_queue(display, queue);
    wl_registry_destroy(registry);
    return status >= 0 && compositor;
}

// A Wayland region is integral in surface coordinates. Keep a boundary cell only when
// every intersecting rendered texel has nonzero alpha, including at fractional scaling.
bool visible_cell(const uint8_t *rgba, int stride, int begin_x, int end_x, int begin_y, int end_y) {
    for (int y = begin_y; y < end_y; ++y) {
        const uint8_t *alpha = rgba + (y * stride + begin_x) * 4 + 3;
        for (int x = begin_x; x < end_x; ++x, alpha += 4) {
            if (*alpha == 0) return false;
        }
    }
    return true;
}

void build_rectangles(const uint8_t *rgba, int pw, int ph, int width, int height) {
    current.clear();
    if (!rgba) return;
    std::vector<Rectangle> row;
    size_t previous_row = 0;
    for (int y = 0; y < height; ++y) {
        const int y0 = y * ph / height, y1 = ((y + 1) * ph + height - 1) / height;
        row.clear();
        int start = -1;
        for (int x = 0; x <= width; ++x) {
            const bool visible = x < width && visible_cell(rgba, pw, x * pw / width,
                    ((x + 1) * pw + width - 1) / width, y0, y1);
            if (visible && start < 0) start = x;
            if (!visible && start >= 0) {
                row.push_back({start, y, x - start, 1});
                start = -1;
            }
        }
        const bool same_spans = current.size() - previous_row == row.size() &&
            std::equal(row.begin(), row.end(), current.begin() + previous_row,
                       [](auto a, auto b) { return a.x == b.x && a.width == b.width; });
        if (same_spans) {
            for (size_t i = previous_row; i < current.size(); ++i) ++current[i].height;
        } else {
            previous_row = current.size();
            current.insert(current.end(), row.begin(), row.end());
        }
    }
}
} // namespace

bool update_region(wl_display *display, wl_surface *surface, const uint8_t *rgba,
                   int pw, int ph, int width, int height) {
    if (!display || !surface) return false;
    if (!compositor && !bind_compositor(display)) {
        release_region();
        return false;
    }
    build_rectangles(rgba, pw, ph, width, height);
    if (surface == last_surface && current == previous) return true;
    wl_region *region = wl_compositor_create_region(compositor);
    if (!region) return false;
    for (const auto &r : current) wl_region_add(region, r.x, r.y, r.width, r.height);
    wl_surface_set_input_region(surface, region);
    wl_region_destroy(region);
    // The image just presented remains attached. Latch hit-testing also when rendering
    // becomes idle immediately after this frame (e.g. when the chat is closed).
    wl_surface_commit(surface);
    wl_display_flush(display);
    last_surface = surface;
    previous.swap(current);
    return true;
}

void release_region() {
    if (compositor) wl_compositor_destroy(compositor);
    if (queue) wl_event_queue_destroy(queue);
    compositor = nullptr;
    queue = nullptr;
    last_surface = nullptr;
    previous.clear();
    current.clear();
}

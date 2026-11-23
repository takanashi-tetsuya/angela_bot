/* Test-only pointer for the private virtual compositor created by pytest. */
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <linux/input-event-codes.h>
#include <wayland-client.h>
#include "fake-input-client.h"

static struct org_kde_kwin_fake_input *pointer;

static void advertised(void *data, struct wl_registry *registry, uint32_t name,
                       const char *interface, uint32_t version) {
    if (!strcmp(interface, org_kde_kwin_fake_input_interface.name) && version >= 3)
        pointer = wl_registry_bind(registry, name, &org_kde_kwin_fake_input_interface, 3);
}

static void removed(void *data, struct wl_registry *registry, uint32_t name) { }

int main(void) {
    const char *socket = getenv("WAYLAND_DISPLAY");
    const char *runtime = getenv("XDG_RUNTIME_DIR");
    char expected[PATH_MAX];
    if (!socket || strcmp(socket, "wayland-angela-input-test") ||
        !runtime || !realpath("runtime", expected) || strcmp(runtime, expected) || getenv("DISPLAY"))
        return 2;

    struct wl_display *display = wl_display_connect(socket);
    if (!display) return 3;
    const struct wl_registry_listener listener = {advertised, removed};
    wl_registry_add_listener(wl_display_get_registry(display), &listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !pointer) {
        fprintf(stderr, "Private compositor did not advertise the test pointer\n");
        return 4;
    }
    org_kde_kwin_fake_input_authenticate(pointer, "Angela compositor test", "Test window hit regions");
    if (wl_display_roundtrip(display) < 0) return 5;
    puts("READY");
    fflush(stdout);
    double x, y;
    while (scanf("%lf %lf", &x, &y) == 2) {
        org_kde_kwin_fake_input_pointer_motion_absolute(pointer, wl_fixed_from_double(x), wl_fixed_from_double(y));
        if (wl_display_roundtrip(display) < 0) return 6;
        org_kde_kwin_fake_input_button(pointer, BTN_LEFT, WL_POINTER_BUTTON_STATE_PRESSED);
        if (wl_display_roundtrip(display) < 0) return 7;
        org_kde_kwin_fake_input_button(pointer, BTN_LEFT, WL_POINTER_BUTTON_STATE_RELEASED);
        if (wl_display_roundtrip(display) < 0) return 8;
        puts("CLICK");
        fflush(stdout);
    }
    wl_display_disconnect(display);
    return 0;
}

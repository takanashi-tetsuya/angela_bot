// Pin only the launcher's native pet surface. KWin can announce the window
// before Godot publishes its app_id, or the launcher can bind after mapping.
const godotPid = __GODOT_PID__;
const appId = "org.angela.Desktop";
let pet = null;

function matches(w) {
    return w.pid === godotPid && w.managed && w.normalWindow && !w.transient && !w.deleted &&
        /^KWin::XdgToplevelWindow\(/.test(String(w)) &&
        String(w.resourceName) === appId && String(w.resourceClass) === appId;
}

function watch(w) {
    if (w.pid !== godotPid || !/^KWin::XdgToplevelWindow\(/.test(String(w))) return;
    function pin() {
        if (!matches(w) || (pet && pet !== w)) return;
        if (!pet && workspace.windowList().filter(matches).length !== 1) return;
        pet = w;
        if (!w.keepAbove) w.keepAbove = true;
    }
    w.windowClassChanged.connect(pin);
    w.keepAboveChanged.connect(pin);
    pin();
}

workspace.windowAdded.connect(watch);
workspace.windowRemoved.connect(w => { if (w === pet) pet = null; });
workspace.windowList().forEach(watch);

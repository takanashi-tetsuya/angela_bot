// Filled in by the launcher: the Godot child's PID and this bridge's D-Bus address.
const godotPid = __GODOT_PID__;
const bridge = __BRIDGE_ADDRESS__;
const appId = "org.angela.Desktop";
const tick = new QTimer();
tick.interval = 150;
let waiting = false;
let lastMoved = 0;
let boundWindow = null;

function candidates() {
    return workspace.windowList().filter(w => String(w.resourceName) === appId && String(w.resourceClass) === appId &&
        w.pid === godotPid && w.normalWindow && !w.transient && w.managed &&
        /^KWin::XdgToplevelWindow\(/.test(String(w)));
}

function usable(w) {
    return !w.deleted && !w.move && !w.resize && !w.minimized && !w.hidden && !w.fullScreen && !w.tile && w.moveable;
}

function rect(r) { return [r.x, r.y, r.width, r.height]; }

function contains(r, x, y, width, height) {
    return x >= r.x && y >= r.y && x + width <= r.x + r.width && y + height <= r.y + r.height;
}

workspace.windowRemoved.connect(function (w) {
    if (String(w.internalId) === boundWindow) tick.stop();
});

tick.timeout.connect(function () {
    if (waiting) return;
    const matches = candidates();
    if (matches.length !== 1) return;
    const w = matches[0];
    if (boundWindow === null) boundWindow = String(w.internalId);
    const dragging = !!(w.move || w.resize);
    if (String(w.internalId) !== boundWindow || (!usable(w) && !dragging)) return;
    const g = w.frameGeometry;
    const area = workspace.clientArea(KWin.PlacementArea, w);
    const observation = JSON.stringify({pid: godotPid, frame: rect(g), area: rect(area), dragging: dragging});
    waiting = true;
    callDBus(bridge, "/Motion", "org.angela.DesktopMotion", "Step", observation, function (reply) {
        waiting = false;
        if (typeof reply !== "string" || reply === "") return;
        const current = candidates();
        if (current.length !== 1 || current[0] !== w || !usable(w)) return;
        const x = Number(reply);
        const f = w.frameGeometry, a = workspace.clientArea(KWin.PlacementArea, w);
        const now = Date.now();
        // Move only one small horizontal step, only if nothing changed meanwhile, and stay in the work area.
        if (!Number.isFinite(x) || now - lastMoved < 120 || Math.abs(x - f.x) > 12.000001) return;
        if (rect(g).join() !== rect(f).join() || rect(area).join() !== rect(a).join()) return;
        if (!contains(a, x, f.y, f.width, f.height)) return;
        w.frameGeometry = {x: x, y: f.y, width: f.width, height: f.height};
        lastMoved = now;
    });
});
tick.start();

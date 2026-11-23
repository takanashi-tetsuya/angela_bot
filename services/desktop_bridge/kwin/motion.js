// These two values are filled by the launcher from the spawned child and session bus.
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
    return !w.deleted && !w.move && !w.resize && !w.minimized && !w.hidden &&
        !w.fullScreen && !w.tile && w.moveable;
}

function rect(r) { return [r.x, r.y, r.width, r.height]; }

workspace.windowRemoved.connect(function (w) {
    if (String(w.internalId) === boundWindow) tick.stop();
});

tick.timeout.connect(function () {
    if (waiting) return;
    const matches = candidates();
    if (matches.length !== 1) return;
    const w = matches[0];
    if (boundWindow === null) boundWindow = String(w.internalId);
    if (String(w.internalId) !== boundWindow || !usable(w)) return;
    const g = w.frameGeometry;
    const area = workspace.clientArea(KWin.PlacementArea, w);
    const observation = JSON.stringify({pid: godotPid, frame: rect(g), area: rect(area)});
    waiting = true;
    callDBus(bridge, "/Motion", "org.angela.DesktopMotion", "Step", observation, function (reply) {
        waiting = false;
        if (typeof reply !== "string" || reply === "") return;
        const current = candidates();
        if (current.length !== 1 || current[0] !== w || !usable(w) || String(w.internalId) !== boundWindow) return;
        const f = w.frameGeometry, a = workspace.clientArea(KWin.PlacementArea, w);
        const target = Number(reply), now = Date.now();
        if (!Number.isFinite(target) || now - lastMoved < 120 || Math.abs(target - f.x) > 12.000001) return;
        const x = f.x + Math.max(-12, Math.min(12, target - f.x));
        if (rect(g).join() !== rect(f).join() || rect(area).join() !== rect(a).join() ||
            x < a.x || x + f.width > a.x + a.width || f.y < a.y || f.y + f.height > a.y + a.height) return;
        w.frameGeometry = {x: x, y: f.y, width: f.width, height: f.height};
        lastMoved = now;
    });
});
tick.start();

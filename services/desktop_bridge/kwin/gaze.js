// Only this client's position relative to its own KWin surface leaves the compositor.
const godotPid = __GODOT_PID__;
const bridge = __BRIDGE_ADDRESS__;
const appId = "org.angela.Desktop";
const timer = new QTimer();
timer.interval = 65;
let pet = null, lastX = null, lastY = null, lastSent = 0;

function matches(w) {
    return w.pid === godotPid && w.normalWindow && !w.transient && w.managed &&
        String(w.resourceName) === appId && String(w.resourceClass) === appId &&
        /^KWin::XdgToplevelWindow\(/.test(String(w));
}

workspace.windowRemoved.connect(w => { if (w === pet) pet = null; });

timer.timeout.connect(() => {
    if (!pet) {
        const matchesPid = workspace.windowList().filter(matches);
        if (matchesPid.length !== 1) return;
        pet = matchesPid[0];
    }
    if (pet.deleted || pet.minimized || pet.hidden || !matches(pet)) return;
    const frame = pet.clientGeometry;
    if (frame.width <= 0 || frame.height <= 0) return;
    // Relative fractions have 1/256-window precision, including on adjacent outputs.
    const cursor = workspace.cursorPos;
    const quantize = v => Math.max(-32767, Math.min(32767, Math.round(256 * v)));
    const x = quantize((cursor.x - frame.x) / frame.width);
    const y = quantize((cursor.y - frame.y) / frame.height);
    const now = Date.now();
    if (x === lastX && y === lastY && now - lastSent < 1000) return;
    lastX = x; lastY = y; lastSent = now;
    // Qt can infer different D-Bus number types for rounded JavaScript coordinates.
    // Publishing a sample needs no answer. KWin skips reply callbacks on an error.
    callDBus(bridge, "/Gaze", "org.angela.DesktopGaze", "Observe", [godotPid, x, y].join(" "));
});
timer.start();

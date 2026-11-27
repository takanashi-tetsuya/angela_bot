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

function contains(r, x, y, width, height) {
    return x >= r.x && y >= r.y && x + width <= r.x + r.width && y + height <= r.y + r.height;
}

function inwardAxis(current, next, min, max) {
    // The bridge preserves fractional placement and may round the nearest
    // boundary inward by less than a logical pixel.
    if (current < min) return next >= current && next < min + 1.000001 && next <= max;
    if (current > max) return next <= current && next > max - 1.000001 && next >= min;
    return next === current;
}

function reenters(f, a, x, y) {
    if (f.width > a.width || f.height > a.height ||
        f.x >= a.x + a.width || f.x + f.width <= a.x || f.y >= a.y + a.height || f.y + f.height <= a.y) return false;
    return (x !== f.x || y !== f.y) &&
        inwardAxis(f.x, x, a.x, a.x + a.width - f.width) &&
        inwardAxis(f.y, y, a.y, a.y + a.height - f.height);
}

// Report only the part of our own frame visible on neighboring outputs.
function secondaryMasks(frame, primary) {
    const masks = [];
    for (const output of workspace.screens) {
        if (output === primary) continue;
        const g = output.geometry;
        const left = Math.max(frame.x, g.x), top = Math.max(frame.y, g.y);
        const right = Math.min(frame.x + frame.width, g.x + g.width);
        const bottom = Math.min(frame.y + frame.height, g.y + g.height);
        if (left < right && top < bottom) {
            masks.push([output.name, (left - g.x) / g.width, (top - g.y) / g.height,
                (right - g.x) / g.width, (bottom - g.y) / g.height]);
        }
    }
    return masks;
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
    const originalOutput = w.output, outputGeometry = rect(w.output.geometry);
    const area = workspace.clientArea(KWin.PlacementArea, w);
    const observation = JSON.stringify({pid: godotPid, frame: rect(g), area: rect(area), dragging: dragging,
        output: {name: w.output.name, geometry: outputGeometry}, masks: secondaryMasks(g, originalOutput)});
    waiting = true;
    callDBus(bridge, "/Motion", "org.angela.DesktopMotion", "Step", observation, function (reply) {
        waiting = false;
        if (typeof reply !== "string" || reply === "") return;
        const current = candidates();
        if (current.length !== 1 || current[0] !== w || !usable(w) || String(w.internalId) !== boundWindow) return;
        const f = w.frameGeometry, a = workspace.clientArea(KWin.PlacementArea, w);
        let target;
        try { target = JSON.parse(reply); } catch (e) { return; }
        const recovery = target !== null && typeof target === "object" && !Array.isArray(target) &&
            Object.keys(target).length === 1 && Array.isArray(target.reentry);
        const coords = recovery ? target.reentry : typeof target === "number" ? [target, f.y] : target;
        if (!Array.isArray(coords) || coords.length !== 2 || !coords.every(Number.isFinite)) return;
        // JSON from the bridge is rounded to six decimals. Keep an unchanged
        // compositor coordinate exact, especially on fractional output scales.
        const x = recovery && Math.abs(coords[0] - f.x) <= .000001 ? f.x : coords[0];
        const y = recovery && Math.abs(coords[1] - f.y) <= .000001 ? f.y : coords[1];
        const now = Date.now();
        if (now - lastMoved < 120 || Math.hypot(x - f.x, y - f.y) > 12.000001) return;
        if (w.output !== originalOutput || rect(w.output.geometry).join() !== outputGeometry.join() ||
            rect(g).join() !== rect(f).join() || rect(area).join() !== rect(a).join() ||
            !contains(w.output.geometry, a.x, a.y, a.width, a.height)) return;
        if (recovery) {
            if (contains(a, f.x, f.y, f.width, f.height) || !reenters(f, a, x, y)) return;
        } else if (!contains(a, f.x, f.y, f.width, f.height) || !contains(a, x, y, f.width, f.height)) return;
        w.frameGeometry = {x: x, y: y, width: f.width, height: f.height};
        lastMoved = now;
    });
});
tick.start();

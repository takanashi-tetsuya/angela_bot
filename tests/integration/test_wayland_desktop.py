"""Opt-in native rendering and Window Rules acceptance on two isolated KWin outputs."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from apps.desktop.launcher import find_godot, materialize_wayland_engine

ROOT = Path(__file__).resolve().parents[2]

# KWin starts this client inside the new display and the new D-Bus session.
SESSION = """#!/bin/sh
set -eu
test -z "${DISPLAY-}"
test "$WAYLAND_DISPLAY" = wayland-angela-test
second=$(kscreen-doctor -j | "$PYTHON" -c 'import json, sys
print(sorted(o["name"] for o in json.load(sys.stdin)["outputs"] if o["enabled"])[1])')
kscreen-doctor "output.$second.scale.2" "output.$second.position.1400,0"
kscreen-doctor -j > outputs.json
script_id=$(qdbus6 org.kde.KWin /Scripting org.kde.kwin.Scripting.loadScript "$PWD/observe.js" angela-test)
qdbus6 org.kde.KWin "/Scripting/Script$script_id" org.kde.kwin.Script.run
WAYLAND_DEBUG=client "$GODOT" --path project --single-window --display-driver wayland --audio-driver Dummy \\
    --script res://probe.gd > godot.log 2> wire.log
touch finished
"""

OBSERVER = """workspace.windowAdded.connect(w => {
    if (String(w.resourceClass) === "org.angela.Desktop") {
        print("ANGELA_RULE " + JSON.stringify({
            above: w.keepAbove, skipTaskbar: w.skipTaskbar, borderless: w.noBorder,
            x: w.frameGeometry.x, y: w.frameGeometry.y
        }));
    }
});"""


def wayland_environment(work):
    env = {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "PYTHON": sys.executable,
        "QT_QUICK_BACKEND": "software",
        "XDG_SESSION_TYPE": "wayland",
        "QT_LOGGING_RULES": "js.debug=true",
    }
    for key, name in (("HOME", "home"), ("XDG_RUNTIME_DIR", "runtime"), ("XDG_CONFIG_HOME", "config"),
                      ("XDG_CACHE_HOME", "cache"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
        (work / name).mkdir(mode=0o700)
        env[key] = str(work / name)
    return env


@pytest.mark.skipif(os.getenv("ANGELA_TEST_KWIN") != "1", reason="Set ANGELA_TEST_KWIN=1 to run virtual KWin")
def test_native_wayland_desktop():
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine, "Set GODOT_BIN to the Godot 4.7.2 executable"
    for tool in ("kwin_wayland", "kscreen-doctor", "qdbus6", "dbus-run-session", "timeout"):
        assert shutil.which(tool), f"The KWin acceptance test requires {tool}"

    with TemporaryDirectory(prefix="angela-wayland-") as directory:
        work = Path(directory)
        env = wayland_environment(work)
        env["GODOT"] = str(materialize_wayland_engine(engine, work))

        version = subprocess.check_output([env["GODOT"], "--version"], env=env, text=True)
        assert version.startswith("4.7.2."), version
        source = ROOT / "apps/desktop"
        project = work / "project"
        project.mkdir()
        shutil.copy2(source / "project.godot", project)
        for name in ("scripts", "scenes", "shaders", "assets/animations", "assets/characters/placeholder"):
            shutil.copytree(source / name, project / name)
        shutil.copy2(Path(__file__).with_name("godot_wayland_probe.gd"), project / "probe.gd")
        imported = subprocess.run([env["GODOT"], "--headless", "--path", project, "--import"], env=env,
                                  capture_output=True, text=True, timeout=50)
        assert imported.returncode == 0 and "ERROR:" not in imported.stderr, imported.stderr

        rule = (ROOT / "infra/kwin/angela.kwinrule").read_text()
        group = rule.splitlines()[0].strip("[]")
        (work / "config/kwinrulesrc").write_text(f"[General]\ncount=1\nrules={group}\n\n{rule}")
        (work / "observe.js").write_text(OBSERVER)
        session = work / "session.sh"
        session.write_text(SESSION)
        session.chmod(0o700)
        with (work / "kwin.log").open("w") as log:
            status = subprocess.run(
                ["timeout", "--kill-after=3", "35", "dbus-run-session", "--", "kwin_wayland",
                 "--virtual", "--output-count", "2", "--width", "1400", "--height", "1000",
                 "--no-global-shortcuts", "--no-lockscreen", "--no-kactivities",
                 "--socket", "wayland-angela-test", "--exit-with-session", session],
                cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        kwin = (work / "kwin.log").read_text(errors="replace")
        godot = (work / "godot.log").read_text() if (work / "godot.log").exists() else ""
        wire = (work / "wire.log").read_text(errors="replace") if (work / "wire.log").exists() else ""
        assert status.returncode == 0 and (work / "finished").exists(), kwin[-4000:] + godot + wire[-1500:]
        assert not re.search(r"ERROR:[^\n]*(icon|square)", wire, re.IGNORECASE), wire[-4000:]
        outputs = json.loads((work / "outputs.json").read_text())["outputs"]
        assert sorted((o["scale"], o["pos"]["x"]) for o in outputs if o["enabled"]) == [(1, 0), (2, 1400)], outputs
        assert re.search(r'xdg_toplevel[^\n]+\.set_app_id\("org\.angela\.Desktop"\)', wire)
        event = re.search(r"ANGELA_RULE (\{[^\n}]*\})", kwin)
        assert event, kwin[-4000:]
        assert json.loads(event[1]) == {"above": True, "skipTaskbar": True, "borderless": True, "x": 48, "y": 64}
        frame = re.search(r"^ANGELA_FRAME (.+)$", godot, re.MULTILINE)
        assert frame, godot + wire[-1500:]
        sample = json.loads(frame[1])
        assert sample["backend"].lower() == "wayland" and sorted(sample["screens"]) == [1, 2], sample
        assert sample["borderless"] and sample["transparent"], sample
        assert sample["avatar_corner_alpha"] == sample["window_corner_alpha"] == 0, sample
        assert sample["avatar_render_size"] == pytest.approx(
            [n * 1.5 for n in sample["avatar_drawable_size"]], abs=1)
        assert sample["avatar_msaa"] == 1  # Godot's MSAA_2X
        assert sample["placeholder"].endswith("/placeholder/observatory.glb") and sample["opaque_samples"] > 50, sample


@pytest.mark.skipif(os.getenv("ANGELA_TEST_KWIN") != "1", reason="Set ANGELA_TEST_KWIN=1 to run virtual KWin")
def test_launcher_window_has_no_compositor_frame_without_user_rules(tmp_path):
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine, "Set GODOT_BIN to the Godot 4.7.2 executable"
    env = wayland_environment(tmp_path)
    env.update(PYTHONPATH=str(ROOT), ANGELA_HOME=env["HOME"], GODOT_BIN=engine, LIBGL_ALWAYS_SOFTWARE="1",
               ALPHA_PROBE=str(Path(__file__).with_name("godot_compositor_alpha.gd")))
    # Another native client can publish exactly the same app_id. Only the
    # process spawned by the launcher should get the keep-above layer.
    materialize_wayland_engine(engine, tmp_path)
    control = tmp_path / "control"
    control.mkdir()
    (control / "project.godot").write_text('config_version=5\n[application]\nconfig/name="org.angela.Desktop"\n'
                                          '[rendering]\nrenderer/rendering_method="gl_compatibility"\n')
    (control / "control.gd").write_text('extends SceneTree\nfunc _initialize():\n\troot.title = "Stack control"\n')
    (tmp_path / "observe.js").write_text("""
const timer = new QTimer();
timer.interval = 100;
let last = "", repeats = 0, testedLower = false, mapped = null;
function rect(r) { return [r.x, r.y, r.width, r.height]; }
timer.timeout.connect(() => {
    const windows = workspace.windowList();
    if (mapped) {
        const other = windows.find(w => w.normalWindow && String(w.resourceClass) === "org.angela.Desktop" &&
            w.pid !== mapped.pid);
        if (other && !other.active) workspace.activeWindow = other;
        if (other && other.active && !other.keepAbove && mapped.keepAbove &&
            workspace.stackingOrder.indexOf(mapped) > workspace.stackingOrder.indexOf(other)) {
            print("ANGELA_STACK_OK");
            timer.stop();
        }
        return;
    }
    const w = windows.find(w => w.normalWindow && w.managed && !w.hidden && !w.minimized &&
        String(w.resourceClass) === "org.angela.Desktop" && String(w.resourceName) === "org.angela.Desktop");
    if (!w || w.clientGeometry.width <= 0 || w.clientGeometry.height <= 0 || !w.keepAbove) return;
    if (!testedLower) {
        testedLower = true;
        w.keepAbove = false;
        return;
    }
    const sample = JSON.stringify({above: w.keepAbove, frame: rect(w.frameGeometry), client: rect(w.clientGeometry)});
    repeats = sample === last ? repeats + 1 : 1;
    last = sample;
    if (repeats === 3) {
        print("ANGELA_LAUNCHER_FRAME " + sample);
        mapped = w;
    }
});
timer.start();
""")
    session = tmp_path / "session.sh"
    session.write_text("""#!/bin/sh
set -eu
test -z "${DISPLAY-}"
test "$WAYLAND_DISPLAY" = wayland-angela-test
screen=$(kscreen-doctor -j | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["outputs"][0]["name"])')
kscreen-doctor "output.$screen.scale.1.25"
script_id=$(qdbus6 org.kde.KWin /Scripting org.kde.kwin.Scripting.loadScript "$PWD/observe.js" angela-border-check)
qdbus6 org.kde.KWin "/Scripting/Script$script_id" org.kde.kwin.Script.run
"$PYTHON" -m apps.desktop.launcher --standalone --no-screen-gaze &
pet=$!
trap 'kill "$pet" 2>/dev/null || true; wait "$pet" || true' EXIT
until grep -q 'ANGELA_LAUNCHER_FRAME ' kwin.log; do kill -0 "$pet"; sleep 0.1; done
# The mapped window may still show the engine's splash. Inspect the private
# compositor's capture after the first avatar frame has actually appeared.
for attempt in 1 2 3 4 5; do
    spectacle -b -n -a -o "$PWD/pet.png"
    if "$GODOT_BIN" --headless --path "$PWD" --script "$ALPHA_PROBE" -- "$PWD/pet.png"; then
        "$PWD/org.angela.Desktop" --path control --display-driver wayland --audio-driver Dummy --script res://control.gd &
        other=$!
        until grep -q ANGELA_STACK_OK kwin.log; do kill -0 "$other"; sleep 0.1; done
        kill "$other"
        wait "$other" || true
        touch finished
        exit 0
    fi
    sleep 0.2
done
exit 1
""")
    session.chmod(0o700)
    with (tmp_path / "kwin.log").open("w") as output:
        run = subprocess.run(
            ["timeout", "--kill-after=3", "40", "dbus-run-session", "--", "kwin_wayland", "--virtual",
             "--no-global-shortcuts", "--no-lockscreen", "--no-kactivities", "--socket", "wayland-angela-test",
             "--exit-with-session", session], cwd=tmp_path, env=env, stdout=output, stderr=subprocess.STDOUT,
        )
    log = (tmp_path / "kwin.log").read_text(errors="replace")
    assert run.returncode == 0 and (tmp_path / "finished").exists(), log[-4000:]
    event = re.search(r"ANGELA_LAUNCHER_FRAME (\{[^\n}]*\})", log)
    assert event, log[-4000:]
    window = json.loads(event[1])
    # noBorder tracks a KWin decoration override. A client-decorated surface
    # can have no decoration while that flag is false.
    assert window["frame"] == pytest.approx(window["client"], abs=0.01), window
    assert window["above"] and "ANGELA_STACK_OK" in log
    assert "ANGELA_ALPHA_OK" in log

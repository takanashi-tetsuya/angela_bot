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


@pytest.mark.skipif(os.getenv("ANGELA_TEST_KWIN") != "1", reason="Set ANGELA_TEST_KWIN=1 to run virtual KWin")
def test_native_wayland_desktop():
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine, "Set GODOT_BIN to the Godot 4.7.2 executable"
    for tool in ("kwin_wayland", "kscreen-doctor", "qdbus6", "dbus-run-session", "timeout"):
        assert shutil.which(tool), f"The KWin acceptance test requires {tool}"

    with TemporaryDirectory(prefix="angela-wayland-") as directory:
        work = Path(directory)
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "PYTHON": sys.executable,
            "GODOT": str(materialize_wayland_engine(engine, work)),
            "QT_QUICK_BACKEND": "software",
            "XDG_SESSION_TYPE": "wayland",
            "QT_LOGGING_RULES": "js.debug=true",
        }
        for key, name in (("HOME", "home"), ("XDG_RUNTIME_DIR", "runtime"), ("XDG_CONFIG_HOME", "config"),
                          ("XDG_CACHE_HOME", "cache"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
            (work / name).mkdir(mode=0o700)
            env[key] = str(work / name)

        version = subprocess.check_output([env["GODOT"], "--version"], env=env, text=True)
        assert version.startswith("4.7.2."), version
        source = ROOT / "apps/desktop"
        project = work / "project"
        project.mkdir()
        shutil.copy2(source / "project.godot", project)
        for name in ("scripts", "scenes", "assets"):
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
        assert sample["placeholder"].endswith("/placeholder/observatory.glb") and sample["opaque_samples"] > 50, sample

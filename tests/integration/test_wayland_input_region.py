"""Verify pixel-shaped Wayland input delivery by clicking through to a second real client."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from apps.desktop.launcher import find_godot, materialize_wayland_engine

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOCKET = "wayland-angela-input-test"


def wait_line(log, prefix, *, count=1, children=(), timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        lines = [s for s in log.read_text(errors="replace").splitlines() if s.startswith(prefix)]
        if len(lines) >= count:
            return lines[count - 1][len(prefix):].strip()
        if any(p.poll() is not None for p in children):
            break
        time.sleep(0.05)
    raise AssertionError(f"Missing {prefix!r} x{count} in {log}: {log.read_text(errors='replace')[-2500:]}")


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def session(work, engine, scale):
    assert os.environ["WAYLAND_DISPLAY"] == SOCKET and not os.getenv("DISPLAY")
    assert Path(os.environ["XDG_RUNTIME_DIR"]) == work / "runtime"
    outputs = json.loads(subprocess.check_output(["kscreen-doctor", "-j"]))["outputs"]
    subprocess.run(["kscreen-doctor", f"output.{outputs[0]['name']}.scale.{scale}"], check=True)
    script_id = subprocess.check_output(["qdbus6", "org.kde.KWin", "/Scripting",
        "org.kde.kwin.Scripting.loadScript", str(work/"observe.js"), "angela-test-geometry"], text=True).strip()
    subprocess.run(["qdbus6", "org.kde.KWin", "/Scripting/Script" + script_id, "org.kde.kwin.Script.run"], check=True)

    with ExitStack() as cleanup:
        pointer = cleanup.enter_context(subprocess.Popen([str(work / "angela-virtual-click")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1))
        cleanup.callback(stop, pointer)
        assert pointer.stdout.readline().strip() == "READY"
        children = []
        def launch(name, project, binary, extra=()):
            stream = cleanup.enter_context((work / (name + ".log")).open("w"))
            p = subprocess.Popen([binary, "--path", str(project), "--single-window", "--display-driver", "wayland",
                "--audio-driver", "Dummy", "--script", str(HERE / "godot_input_region_probe.gd"), *extra],
                stdout=stream, stderr=subprocess.STDOUT)
            cleanup.callback(stop, p)
            children.append(p)
            return work / (name + ".log")

        back = launch("receiver", work / "receiver", str(work / "org.angela.Receiver"), ["--", "--receiver"])
        wait_line(back, "RECEIVER_READY", children=children)
        front = launch("angela", work / "project", str(work / "org.angela.Desktop"))
        targets = json.loads(wait_line(front, "TARGETS ", children=children, timeout=20))
        x, y, width, height = json.loads(wait_line(work / "kwin.log", "js: HIT_FRAME ", children=children))
        assert width > 0 and height > 0
        assert targets["texture"][0] == pytest.approx(width * scale, abs=1)
        assert targets["texture"][1] == pytest.approx(height * scale, abs=1)

        def click(relative):
            pointer.stdin.write(f"{x + width * relative[0]} {y + height * relative[1]}\n")
            pointer.stdin.flush()
            assert pointer.stdout.readline().strip() == "CLICK"
        # First prove the pointer and backing client receive real events outside the pet.
        click([1.08, 0.4])
        wait_line(back, "RECEIVER_CLICK", children=children)
        click(targets["gap"])
        wait_line(back, "RECEIVER_CLICK", count=2, children=children)
        click(targets["bottom"])
        wait_line(back, "RECEIVER_CLICK", count=3, children=children)
        click(targets["solid"])
        controls = json.loads(wait_line(front, "CONTROLS ", children=children))
        click(controls["corner"])
        wait_line(back, "RECEIVER_CLICK", count=4, children=children)
        click(controls["composer"])
        wait_line(front, "COMPOSER_CLICK", children=children)
        click(controls["close"])
        wait_line(front, "CHAT_CLOSED", children=children)
        # Wait for the next surface commit in the idle frame-rate mode.
        time.sleep(0.3)
        click(controls["composer"])
        wait_line(back, "RECEIVER_CLICK", count=5, children=children)
        click(targets["solid"])
        wait_line(front, "CONTROLS ", count=2, children=children)
        assert back.read_text().count("RECEIVER_CLICK") == 5
    (work / "complete").touch()


def build_pointer(work):
    protocol = "/usr/share/plasma-wayland-protocols/fake-input.xml"
    subprocess.run(["wayland-scanner", "client-header", protocol, str(work/"fake-input-client.h")], check=True)
    subprocess.run(["wayland-scanner", "private-code", protocol, str(work/"fake-input.c")], check=True)
    binary = work / "angela-virtual-click"
    subprocess.run(["cc", "-I", str(work), str(HERE / "wayland_input_click.c"), str(work / "fake-input.c"),
                    "-lwayland-client", "-lm", "-o", str(binary)], check=True)
    apps = work / "data" / "applications"
    apps.mkdir()
    # Declare the test driver's protocol in the *isolated* session's application metadata.
    (apps / "angela-virtual-click.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Angela virtual pointer test\nExec={binary}\n"
        "X-KDE-Wayland-Interfaces=org_kde_kwin_fake_input\n")


@pytest.mark.skipif(os.getenv("ANGELA_TEST_KWIN") != "1", reason="Requires isolated KWin and Wayland development tools")
@pytest.mark.parametrize("scale", [1, 1.25, 2])
def test_clicks_follow_the_rendered_alpha(tmp_path, scale):
    work = tmp_path
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine
    from test_wayland_desktop import wayland_environment
    env = wayland_environment(work)
    env.update(PYTHONPATH=str(ROOT), ANGELA_HOME=env["HOME"], LIBGL_ALWAYS_SOFTWARE="1",
               GODOT_WAYLAND_DISABLE_LIBDECOR="1")
    project = work / "project"
    shutil.copytree(ROOT/"apps/desktop", project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    from apps.desktop.wayland_input import prepare_input_region
    prepare_input_region(engine, project)
    subprocess.run([engine, "--headless", "--path", str(project), "--import"],
                   env=env, check=True, capture_output=True, timeout=90)
    os.link(materialize_wayland_engine(engine, work), work / "org.angela.Receiver")
    (work/"receiver").mkdir()
    (work/"receiver"/"project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="org.angela.Receiver"\n'
        '[display]\nwindow/size/viewport_width=950\nwindow/size/viewport_height=740\nwindow/size/borderless=true\n'
        '[rendering]\nrenderer/rendering_method="gl_compatibility"\n')
    rule = (ROOT/"infra/kwin/angela.kwinrule").read_text()
    (work/"config/kwinrulesrc").write_text(
        "[General]\ncount=2\nrules=Angela Desktop,Receiver\n\n" + rule +
        "\n[Receiver]\nDescription=Test backing window\nwmclass=^org[.]angela[.]Receiver (org[.]angela[.]Receiver)?$\nwmclassmatch=3\nwmclasscomplete=true\n"
        "position=0,0\npositionrule=2\nbelow=true\nbelowrule=2\n")
    (work/"observe.js").write_text("""
const tick = new QTimer(); tick.interval=120;
tick.timeout.connect(() => {
    const w=workspace.windowList().find(w => String(w.resourceClass)==="org.angela.Desktop" && w.normalWindow);
    if (!w || w.clientGeometry.width < 100) return;
    const r=w.clientGeometry;
    print("HIT_FRAME "+ JSON.stringify([r.x,r.y,r.width,r.height]));
    tick.stop();
}); tick.start();
""")
    build_pointer(work)
    client = work / "observe"
    client.write_text(f'#!{sys.executable}\nimport runpy, sys\nsys.argv={ [str(__file__), str(work), engine, str(scale)]!r}\n'
                      'runpy.run_path(sys.argv[0], run_name="__main__")\n')
    client.chmod(0o700)
    with (work/"kwin.log").open("w") as log:
        run = subprocess.run(["timeout", "--kill-after=2", "55", "dbus-run-session", "--", "kwin_wayland", "--virtual",
                        "--width", "1920", "--height", "1500", "--no-global-shortcuts", "--no-lockscreen",
                        "--no-kactivities", "--socket", SOCKET, "--exit-with-session", str(client)],
                       env=env, cwd=work, stdout=log, stderr=log)
    assert run.returncode == 0 and (work / "complete").is_file(), (work / "kwin.log").read_text(errors="replace")[-4500:]


if __name__ == "__main__":
    session(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))

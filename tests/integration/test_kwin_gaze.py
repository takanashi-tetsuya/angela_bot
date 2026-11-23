"""Move the private compositor's test pointer beyond Angela and observe her actual gaze."""
from contextlib import ExitStack
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def run_launcher():
    from apps.desktop import launcher
    from dbus_next import Message
    from services.desktop_bridge import GazeBridge
    original = launcher._run_godot
    handle_message = GazeBridge._message
    rejected = False

    def reject_first_sample(bridge, msg):
        nonlocal rejected
        if not rejected and msg.sender == bridge._kwin and msg.path == "/Gaze" and msg.member == "Observe":
            rejected = True
            print("Rejected one isolated test sample", flush=True)
            return Message.new_error(msg, "org.angela.Invalid", "Injected transient rejection")
        return handle_message(bridge, msg)

    async def observe(executable, args, env, on_started=None):
        if "--display-driver" in args:
            args = [*args, "--script", str(HERE / "godot_screen_gaze_probe.gd")]
        return await original(executable, args, env, on_started)

    launcher._run_godot = observe
    GazeBridge._message = reject_first_sample
    raise SystemExit(launcher.main(["--standalone", "--kwin-movement", *sys.argv[2:]]))


def session(work):
    from test_wayland_input_region import SOCKET, stop
    assert os.environ["WAYLAND_DISPLAY"] == SOCKET and Path(os.environ["XDG_RUNTIME_DIR"]) == work / "runtime"
    outputs = [o["name"] for o in json.loads(subprocess.check_output(["kscreen-doctor", "-j"]))["outputs"] if o["enabled"]]
    assert len(outputs) == 2
    subprocess.run(["kscreen-doctor", f"output.{outputs[0]}.position.0,0", f"output.{outputs[1]}.scale.1.25",
                    f"output.{outputs[1]}.position.1400,0"], check=True)
    with ExitStack() as stack:
        pointer = stack.enter_context(subprocess.Popen([str(work/"angela-virtual-click")], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, bufsize=1))
        stack.callback(stop, pointer)
        assert pointer.stdout.readline().strip() == "READY"
        log_path = work / "avatar.log"
        log = stack.enter_context(log_path.open("w"))
        pet = subprocess.Popen([sys.executable, str(Path(__file__)), "pet"], stdout=log, stderr=log)
        stack.callback(stop, pet)
        runtime = work / "runtime"

        def wait_for(condition):
            until = time.monotonic() + 15
            while time.monotonic() < until:
                if condition():
                    return
                assert pet.poll() is None, log_path.read_text()
                time.sleep(0.05)
            raise AssertionError(log_path.read_text()[-2500:])

        wait_for(lambda: any(d.joinpath("sample").exists() for d in runtime.glob("angela-gaze-*")))
        assert "Rejected one isolated test sample" in log_path.read_text()
        sample, = runtime.glob("angela-gaze-*/sample")
        initial = int(sample.read_text().split()[0])
        wait_for(lambda: int(sample.read_text().split()[0]) >= initial + 2)
        channels = list(runtime.glob("angela-gaze-*")) + list(runtime.glob("angela-motion-*"))
        assert len(channels) == 2

        script_names = []
        for channel in channels:
            source, = channel.glob("*.js")
            bus_id = re.search(r'const bridge = ":(\d+)\.(\d+)";', source.read_text())
            assert bus_id
            script_names.append(f"angela-{source.stem}-{bus_id[1]}-{bus_id[2]}")

        def loaded(name):
            return subprocess.check_output(["qdbus6", "org.kde.KWin", "/Scripting",
                "org.kde.kwin.Scripting.isScriptLoaded", name], text=True).strip() == "true"

        assert all(loaded(name) for name in script_names)
        def move_and_check(x, y, predicate):
            start = log_path.stat().st_size
            pointer.stdin.write(f"{x} {y}\n")
            pointer.stdin.flush()
            assert pointer.stdout.readline().strip() == "CLICK"
            head = []
            def matched():
                for line in log_path.read_text()[start:].splitlines():
                    if line.startswith("GAZE "):
                        gx, gy, *rotation = map(float, line.split()[1:])
                        if predicate(gx, gy):
                            head.extend(rotation)
                            return True
                return False
            wait_for(matched)
            return head

        # The pet starts around (600, 280) on the first output. All three targets are outside its surface.
        left = move_and_check(20, 20, lambda x, y: x < -0.65 and y < -0.20)
        right = move_and_check(2100, 70, lambda x, y: x > 0.85 and y < -0.08)
        # A quaternion dot product below cos(2.5°) means the rendered head rotated over 5°.
        assert abs(sum(x * y for x, y in zip(left, right, strict=True))) < 0.999
        move_and_check(690, 890, lambda x, y: y > 0.85 and abs(x) < 0.35)
        pet.terminate()
        assert pet.wait(timeout=12) in (0, 143)
        assert all(not d.exists() for d in channels)
        assert not any(loaded(name) for name in script_names)
        with (work / "local.log").open("w") as local_log:
            disabled = subprocess.Popen([sys.executable, str(Path(__file__)), "pet", "--no-screen-gaze"],
                                        stdout=local_log, stderr=local_log)
            stack.callback(stop, disabled)
            until = time.monotonic() + 12
            while "GAZE " not in (work / "local.log").read_text():
                assert disabled.poll() is None and time.monotonic() < until, (work / "local.log").read_text()
                time.sleep(0.05)
            assert not list(runtime.glob("angela-gaze-*"))
            assert len(list(runtime.glob("angela-motion-*"))) == 1
    (work / "done").touch()


@pytest.mark.skipif(os.getenv("ANGELA_TEST_KWIN") != "1", reason="Requires the isolated KWin compositor")
def test_desktop_gaze_across_two_outputs(tmp_path):
    from apps.desktop.launcher import find_godot
    from test_wayland_desktop import wayland_environment
    from test_wayland_input_region import SOCKET, build_pointer
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine
    env = wayland_environment(tmp_path)
    env.update(PYTHONPATH=os.pathsep.join((str(ROOT), str(HERE))), GODOT_BIN=engine, LIBGL_ALWAYS_SOFTWARE="1",
               ANGELA_HOME=env["HOME"])
    rule = (ROOT/"infra/kwin/angela.kwinrule").read_text().replace("position=48,64", "position=560,280")
    (tmp_path/"config/kwinrulesrc").write_text("[General]\ncount=1\nrules=Angela Desktop\n" + rule)
    build_pointer(tmp_path)
    runner = tmp_path / "observe"
    runner.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[str(Path(__file__)), str(tmp_path)]!r}\n"
                      "runpy.run_path(sys.argv[0],run_name='__main__')\n")
    runner.chmod(0o700)
    with (tmp_path/"kwin.log").open("w") as log:
        run = subprocess.run(["timeout", "65", "dbus-run-session", "--", "kwin_wayland", "--virtual",
            "--width", "1400", "--height", "960", "--output-count", "2", "--no-global-shortcuts", "--no-lockscreen",
            "--no-kactivities", "--socket", SOCKET, "--exit-with-session", runner], cwd=tmp_path, env=env, stdout=log, stderr=log)
    assert run.returncode == 0 and (tmp_path/"done").exists(), (tmp_path/"kwin.log").read_text()[-3500:]


if __name__ == "__main__":
    if sys.argv[1] == "pet":
        run_launcher()
    else:
        session(Path(sys.argv[1]))

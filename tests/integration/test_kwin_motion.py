"""Opt-in native Wayland test using only two virtual outputs and a private session bus."""

import asyncio
from contextlib import AsyncExitStack
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import pytest

from services.desktop_bridge import KWinBridge
from services.perception.exploration import Exploration
from services.perception.world import Detection
from websockets.asyncio.server import serve

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


class ObservedBridge(KWinBridge):
    def __init__(self):
        super().__init__()
        self.frames = []

    def _next(self, raw):
        answer = super()._next(raw)
        self.last_observation = json.loads(raw)
        frame = self.last_observation["frame"]
        if not self.frames or frame != self.frames[-1]:
            self.frames.append(frame)
        return answer


async def observe(work, engine):
    assert Path(os.environ["XDG_RUNTIME_DIR"]) == work / "runtime" and not os.getenv("DISPLAY")
    assert (work / "runtime" / os.environ["WAYLAND_DISPLAY"]).is_socket()
    outputs = json.loads(subprocess.check_output(["kscreen-doctor", "-j"]))["outputs"]
    second = sorted((o for o in outputs if o["enabled"]), key=lambda o: o["pos"]["x"])[1]["name"]
    subprocess.run(["kscreen-doctor", f"output.{second}.scale.1.25", f"output.{second}.position.1240,0"], check=True)
    (work / "outputs.json").write_bytes(subprocess.check_output(["kscreen-doctor", "-j"]))
    argv = [engine, "--path", str(work / "project"), "--display-driver", "wayland", "--audio-driver", "Dummy",
            "--single-window", "--script", str(HERE / "godot_kwin_walk_probe.gd")]
    async with AsyncExitStack() as stack:
        token = secrets.token_urlsafe(32)
        sessions = asyncio.Queue()
        async def session(peer):
            assert "autonomy.v1" in peer.request.headers["X-Angela-Features"]
            hello = json.loads(await peer.recv())
            assert hello == {"type": "session.hello", "payload": {"token": token}}
            for kind in ("session.ready", "autonomy.supported"):
                await peer.send(json.dumps({"type": kind, "payload": {}}))
            await sessions.put(peer)
            await peer.wait_closed()
        server = await stack.enter_async_context(serve(session, "127.0.0.1", 0))
        port = server.sockets[0].getsockname()[1]
        bridges = []
        children = []
        for index in range(2):
            bridge = await stack.enter_async_context(ObservedBridge())
            bridges.append(bridge)
            if index == 0:
                script = work / "inspect.js"
                script.write_text("""
workspace.windowAdded.connect(function (w) {
    if (String(w.resourceClass) === "org.angela.Desktop") {
        print("PROBE_RULES", w.resourceName, w.resourceClass, w.keepAbove, w.skipTaskbar, w.noBorder);
    }
});
""")
                number, = await bridge._call(bridge._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                             "loadScript", "ss", [str(script), "inspect-angela"])
                await bridge._call(bridge._kwin, f"/Scripting/Script{number}", "org.kde.kwin.Script", "run")
                await bridge._call(bridge._kwin, "/KWin", "org.kde.KWin", "reconfigure")
                await asyncio.sleep(.5)
            log = stack.enter_context((work / f"godot-{index}.log").open("w"))
            channel = dict(bridge.environment, ANGELA_DESKTOP_PORT=str(port), ANGELA_DESKTOP_TOKEN=token) if index == 0 else {}
            env = dict(os.environ, **channel,
                       XDG_DATA_HOME=str(work / f"data-{index}"), XDG_CACHE_HOME=str(work / f"cache-{index}"))
            child = await asyncio.create_subprocess_exec(*argv, env=env, stdout=log, stderr=log)
            children.append(child)
            await bridge.bind_process(child.pid)
        try:
            async with asyncio.timeout(440 if "ANGELA_TEST_GROUND_MODEL" in os.environ else 82):
                peer = await sessions.get()
                async def receive(kind):
                    while True:
                        event = json.loads(await peer.recv())
                        if event["type"] == kind:
                            return event["payload"]
                while True:
                    ready = await receive("autonomy.ready")
                    if "walk" in ready["actions"] and "approach" in ready.get("skills", []):
                        break
                await asyncio.sleep(31)  # The old local timer used to move an otherwise idle pet every 30 s.
                assert len(bridges[0].frames) == 1, bridges[0].frames
                async def walk(request_id):
                    await peer.send(json.dumps({"type": "autonomy.perform", "payload": {
                        "id": request_id, "action": "walk", "target": "desktop", "duration": 9,
                        "priority": 25, "interruptible": True}}))
                    for status in ("started", "completed"):
                        receipt = await receive("autonomy.result")
                        assert (receipt["id"], receipt["status"], receipt["detail"]) == (
                            request_id, status, "compositor_confirmed"), receipt
                await walk("1" * 32)
                # Simulate the user placing this one pet on the other output.
                # The client still has no coordinate setter or screen selector.
                place = work / "place.js"
                place.write_text("""
const pet = workspace.windowList().find(w => w.pid === POT && w.normalWindow &&
    String(w.resourceClass) === "org.angela.Desktop");
const output = workspace.screens.find(o => o !== pet.output);
const area = workspace.clientArea(KWin.PlacementArea, output, workspace.currentDesktop);
const f = pet.frameGeometry;
pet.frameGeometry = {x:area.x + 130, y:area.y + 20, width:f.width, height:f.height};
""".replace("POT", str(children[0].pid)))
                index, = await bridge._call(bridge._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                             "loadScript", "ss", [str(place), "angela-test-place"])
                await bridge._call(bridge._kwin, f"/Scripting/Script{index}", "org.kde.kwin.Script", "run")
                await asyncio.sleep(5.1)
                await walk("2" * 32)
                async def skill(index, name, target=None, duration=1):
                    fields = dict(id=f"{index:032x}", skill=name, duration=duration)
                    if target is not None:
                        fields["target"] = target
                    await peer.send(json.dumps({"type": "autonomy.skill", "payload": fields}))
                async def result(index, status):
                    row = await receive("autonomy.result")
                    assert (row["id"], row["status"]) == (f"{index:032x}", status), row
                    return row
                point = dict(display=second, x=.83, y=.83, box=[.72, .67, .95, .96])
                await skill(3, "approach", dict(point, display="unmapped-output"))
                await result(3, "unavailable")
                async def publish(kind, **payload):
                    await peer.send(json.dumps({"type": kind, "payload": payload}))
                planner = Exploration(asyncio.get_running_loop().time, publish, lambda *_: None)
                planner.skills = set(ready["skills"])
                if "ANGELA_TEST_GROUND_MODEL" in os.environ:
                    from tests.perception.grounded_desktop_fixture import ground_chart
                    detection = await ground_chart(planner, second, work, os.environ["ANGELA_TEST_GROUND_MODEL"],
                                                   os.environ["ANGELA_TEST_GROUND_BINARY"])
                    (work / "grounding.json").write_text(json.dumps(detection))
                else:
                    planner.world.update([Detection("chart", tuple(point["box"]), .96)], planner.clock(), display=second)
                chart = planner.candidate("curious", "survey", busy=False)
                assert chart is not None and chart.kind == "chart"
                (work / "selected-chart.json").write_text(json.dumps(chart.bounds))
                async def phase(name, terminal="completed"):
                    assert await planner.drive(chart) and planner.active["skill"] == name
                    for status in ("started", terminal):
                        row = await receive("autonomy.result")
                        assert row["id"] == planner.active["id"] and row["status"] == status, row
                        assert planner.receipt(row)
                    assert planner.active is None
                    return row
                await phase("observe")
                await asyncio.sleep(5.1)
                assert (await phase("approach"))["detail"] == "box_kept_clear"
                assert planner.origin == planner.destination and planner.phases[0] == "turn_toward"
                # A full-output chart has no free side. Place its focus by the
                # previously confirmed frame and request a second real observation.
                await asyncio.sleep(max(0, bridges[0]._walk.last_request + 5.15 - asyncio.get_running_loop().time()))
                surface = bridges[0]._surface
                o = next(o for o in json.loads((work / "outputs.json").read_text())["outputs"] if o["name"] == second)
                logical_width = o["size"]["width"] / o["scale"]
                broad = dict(display=second, x=surface["x"] + surface["width"] + 18 / logical_width,
                             y=surface["y"] + .43 * surface["height"], box=[0, 0, 1, 1])
                await skill(8, "approach", broad, duration=8)
                assert (await result(8, "started"))["detail"] == "at_target"
                assert (await result(8, "completed"))["detail"] == "already_near_point"
                await phase("turn_toward")
                await phase("crouch_and_examine", "interrupted")
                assert not planner.phases and planner.target is None and chart.explored_at is None
                assert await receive("autonomy.touch") == {"kind": "tap", "reaction": "startled", "focused": True}
                async with asyncio.timeout(3):
                    while "TOUCH " not in (work / "godot-0.log").read_text():
                        await asyncio.sleep(.05)
            (work / "frames.json").write_text(json.dumps([bridge.frames for bridge in bridges]))
            # Place this one test window across the monitor seam and check actual
            # KWin intersections against both logical output geometries.
            place = work / "straddle.js"
            place.write_text("""
const pet = workspace.windowList().find(w => w.pid === POT && w.normalWindow &&
    String(w.resourceClass) === "org.angela.Desktop");
const seam = Math.max(...workspace.screens.map(o => o.geometry.x));
const f = pet.frameGeometry;
pet.frameGeometry = {x:seam - Math.floor(f.width/2), y:74, width:f.width, height:f.height};
""".replace("POT", str(children[0].pid)))
            index, = await bridge._call(bridge._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                         "loadScript", "ss", [str(place), "angela-test-straddle"])
            await bridge._call(bridge._kwin, f"/Scripting/Script{index}", "org.kde.kwin.Script", "run")
            async with asyncio.timeout(4):
                while not (surface := bridges[0].observed_surface()) or not surface["masks"]:
                    await asyncio.sleep(.05)
            from types import SimpleNamespace
            import numpy as np
            from services.perception.session import ScreenAwareness
            session = ScreenAwareness(planner, None, None)
            session.motion_surface = bridges[0].observed_surface
            x, y, w, h = bridges[0].frames[-1]
            for output in json.loads((work / "outputs.json").read_text())["outputs"]:
                if not output["enabled"]:
                    continue
                sx, sy = output["pos"]["x"], output["pos"]["y"]
                sw, sh = (output["size"][dim] / output["scale"] for dim in ("width","height"))
                expected = (max(0, (x-sx)/sw), max(0, (y-sy)/sh), min(1,(x+w-sx)/sw), min(1,(y+h-sy)/sh))
                pixels = np.full((100, 100, 3), 255, np.uint8)
                actual = session._exclude_avatar(SimpleNamespace(display=output["name"],region=(0,0,1,1)), pixels)
                assert actual == pytest.approx(expected) and (~pixels.any(axis=2)).any() and pixels.any()
            assert surface["display"] not in surface["masks"] and len(surface["masks"]) == 1
            (work / "straddle.json").write_text(json.dumps({"frame": [x,y,w,h], "surface":surface}))
            from tests.integration.kwin_reentry_check import check_reentry
            await check_reentry(work, bridges)
        finally:
            for child in children:
                if child.returncode is None:
                    child.terminate()
            await asyncio.gather(*(child.wait() for child in children))


def test_isolated_kwin_motion(tmp_path):
    if os.environ.get("ANGELA_TEST_KWIN") != "1":
        pytest.skip("Set ANGELA_TEST_KWIN=1 for the isolated KWin compositor test")
    from apps.desktop.launcher import find_godot, materialize_wayland_engine

    engine = find_godot(os.environ.get("GODOT_BIN"))
    assert engine and shutil.which("kwin_wayland") and shutil.which("dbus-run-session")
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "QT_QUICK_BACKEND": "software"}
    for key, name in {"HOME": "home", "XDG_RUNTIME_DIR": "runtime", "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data",
                      "XDG_STATE_HOME": "state", "XDG_CACHE_HOME": "cache"}.items():
        (tmp_path / name).mkdir(mode=0o700)
        env[key] = str(tmp_path / name)
    env.update(PYTHONPATH=str(ROOT), LIBGL_ALWAYS_SOFTWARE="1", XDG_SESSION_TYPE="wayland")
    if os.environ.get("ANGELA_TEST_KWIN_VISION") == "1":
        from services.perception.vision import LocalQwenVision
        vision = LocalQwenVision()
        assert vision.installed, "Prepare the local vision weights and llama-server first"
        env.update(ANGELA_TEST_GROUND_MODEL=str(vision.directory.resolve()),
                   ANGELA_TEST_GROUND_BINARY=str(Path(vision.binary).resolve()),
                   CUDA_VISIBLE_DEVICES="", ROCR_VISIBLE_DEVICES="")
    rule = (ROOT / "infra/kwin/angela.kwinrule").read_text()
    (tmp_path / "config/kwinrulesrc").write_text("[General]\nrules=Angela Desktop\ncount=1\n\n" + rule)
    project = tmp_path / "project"
    shutil.copytree(ROOT / "apps/desktop", project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    subprocess.run([engine, "--headless", "--path", str(project), "--import"], env=env, capture_output=True,
                   check=True, timeout=50)
    engine = str(materialize_wayland_engine(engine, tmp_path))
    child = tmp_path / "observe"
    child.write_text(f'#!{sys.executable}\nimport runpy, sys\nsys.argv = [{str(__file__)!r}, '
                     f'{str(tmp_path)!r}, {engine!r}]\nrunpy.run_path(sys.argv[0], run_name="__main__")\n')
    child.chmod(0o700)
    command = ["dbus-run-session", "--", "kwin_wayland", "--virtual", "--width", "1240", "--height", "810",
               "--output-count", "2", "--no-global-shortcuts", "--no-lockscreen", "--no-kactivities",
               "--exit-with-session", str(child)]
    log = tmp_path / "kwin.log"
    with log.open("w") as out:
        subprocess.run(command, env=env, stdout=out, stderr=out, timeout=465 if "ANGELA_TEST_GROUND_MODEL" in env else 95)
    assert (tmp_path / "frames.json").exists(), log.read_text()[-4000:]
    assert (tmp_path / "straddle.json").exists(), log.read_text()[-4000:]
    assert (tmp_path / "reentry.json").exists(), log.read_text()[-4000:]
    print("Work area recovery", (tmp_path / "reentry.json").read_text())
    print("Straddling outputs", (tmp_path / "straddle.json").read_text())
    first, other = json.loads((tmp_path / "frames.json").read_text())
    outputs = json.loads((tmp_path / "outputs.json").read_text())["outputs"]
    assert sorted((o["pos"]["x"], o["scale"]) for o in outputs if o["enabled"]) == [(0, 1), (1240, 1.25)]
    assert log.read_text().count("PROBE_RULES org.angela.Desktop org.angela.Desktop true true true") == 2
    assert len(other) == 1, other
    assert len(first) > 26, first
    assert first[8][0] - first[0][0] == pytest.approx(96)
    assert first[9][0] >= 1240 and first[17][0] - first[9][0] == pytest.approx(-96), first
    for run in (first[:9], first[9:18]):
        assert all(abs(b[0] - a[0]) == pytest.approx(12) and b[1:] == pytest.approx(a[1:])
                   for a, b in zip(run, run[1:]))
    approached = first[17:]
    assert all(0 < math.dist(a[:2], b[:2]) <= 12.001 for a, b in zip(approached, approached[1:]))
    assert math.dist(approached[0][:2], approached[-1][:2]) > 96
    output = next(o for o in outputs if o["pos"]["x"] == 1240)
    pos = output["pos"]
    width, height = output["size"]["width"] / output["scale"], output["size"]["height"] / output["scale"]
    x, y, w, h = approached[-1]
    def gap(bounds):
        bx0, by0, bx1, by1 = bounds
        return math.hypot(max(x-pos["x"]-width*bx1, 0, pos["x"]+width*bx0-x-w),
                          max(y-pos["y"]-height*by1, 0, pos["y"]+height*by0-y-h))
    selected = json.loads((tmp_path / "selected-chart.json").read_text())
    clearance = gap(selected)
    assert 17 <= clearance <= 19, (clearance, approached[-1], selected)
    if "ANGELA_TEST_GROUND_MODEL" in env:
        grounding = json.loads((tmp_path / "grounding.json").read_text())
        actual_gap = gap(grounding["truth"]["chart"])
        print("Synthetic desktop grounding", grounding, "true chart clearance", actual_gap)
        assert 0 < actual_gap <= 60, (actual_gap, selected, grounding)
    text = (tmp_path / "godot-0.log").read_text()
    assert text.count("MOTION_ANIMATION true walk") == 3
    gaze = json.loads(next(line.split(" ", 1)[1] for line in text.splitlines() if line.startswith("APPROACH_GAZE ")))
    assert gaze["samples"] >= 2 and gaze["excursion_deg"] > .25, gaze
    metrics = [json.loads(line.split(" ", 1)[1]) for line in text.splitlines() if line.startswith("GAIT ")]
    assert metrics[0]["yaw"] > 45 and metrics[1]["yaw"] < -45, metrics
    assert all(row["stride_world"] > 0 and row["rate"] > 0 and 0 < row["phase"] <= row["target"] + 0.001 for row in metrics)
    touch = json.loads(next(line.split(" ", 1)[1] for line in text.splitlines() if line.startswith("TOUCH ")))
    assert abs(touch["before"]["yaw"]) > 120 and touch["before"]["base"] == "examine_crouch"
    assert touch["before"]["hip_drop"] > .01 and touch["emotion"] == "surprised" and touch["chat_toggled"], touch
    print(f"Approach {approached[0][:2]} -> {approached[-1][:2]}, box clearance {clearance:.2f} logical px.")
    print("Gait", metrics, "Approach gaze", gaze, "Touch", touch)
    assert "MOTION_ANIMATION" not in (tmp_path / "godot-1.log").read_text()
    assert first[0][:2] == [48, 64] and other[0][:2] == [48, 64], (first[0], other[0])


if __name__ == "__main__":
    asyncio.run(observe(Path(sys.argv[1]), sys.argv[2]))

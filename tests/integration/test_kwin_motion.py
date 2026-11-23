"""Opt-in native Wayland test using only two virtual outputs and a private session bus."""

import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import pytest

from services.desktop_bridge import KWinBridge
from services.core.agent import DesktopAgent

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


class ObservedBridge(KWinBridge):
    def __init__(self):
        super().__init__()
        self.frames = []

    def _next(self, raw):
        answer = super()._next(raw)
        frame = json.loads(raw)["frame"]
        if not self.frames or frame != self.frames[-1]:
            self.frames.append(frame)
        return answer


async def observe(work, engine):
    assert Path(os.environ["XDG_RUNTIME_DIR"]) == work / "runtime" and not os.getenv("DISPLAY")
    assert (work / "runtime" / os.environ["WAYLAND_DISPLAY"]).is_socket()
    argv = [engine, "--path", str(work / "project"), "--display-driver", "wayland", "--audio-driver", "Dummy",
            "--single-window", "--script", str(HERE / "godot_kwin_walk_probe.gd")]
    async with AsyncExitStack() as stack:
        token = secrets.token_urlsafe(32)
        agent = DesktopAgent(token, mock=True)
        stack.push_async_callback(agent.close)
        port = await agent.start(0)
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
            # The first walk comes from the AI event, the return trip from the unmodified local idle timer.
            async with asyncio.timeout(48):
                while (work / "godot-0.log").read_text().count("MOTION_ANIMATION false idle") < 2:
                    assert all(ch.returncode is None for ch in children)
                    await asyncio.sleep(0.1)
            (work / "frames.json").write_text(json.dumps([bridge.frames for bridge in bridges]))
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
        subprocess.run(command, env=env, stdout=out, stderr=out, timeout=58)
    assert (tmp_path / "frames.json").exists(), log.read_text()[-4000:]
    first, other = json.loads((tmp_path / "frames.json").read_text())
    assert log.read_text().count("PROBE_RULES org.angela.Desktop org.angela.Desktop true true true") == 2
    assert len(other) == 1, other
    assert len(first) == 17 and first[8][0] - first[0][0] == pytest.approx(96) and first[0] == first[-1], first
    assert all(abs(b[0] - a[0]) == pytest.approx(12) and b[1:] == pytest.approx(a[1:])
               for a, b in zip(first, first[1:]))
    assert (tmp_path / "godot-0.log").read_text().count("MOTION_ANIMATION true walk") == 2
    assert "MOTION_ANIMATION" not in (tmp_path / "godot-1.log").read_text()
    assert first[0][:2] == [48, 64] and other[0][:2] == [48, 64], (first[0], other[0])


if __name__ == "__main__":
    asyncio.run(observe(Path(sys.argv[1]), sys.argv[2]))

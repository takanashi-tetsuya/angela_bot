import json
import os
import stat
import sys
import time

import pytest

from angela.surfaces.desktop import launcher
from angela.surfaces.desktop.kwin import GazeBridge, MotionBridge
from angela.surfaces.desktop.kwin.motion import STEP, WALK_COOLDOWN, WALK_LENGTH, Rect, Walk

from .conftest import make_config

AREA = Rect(0, 0, 1920, 1040)


def frame(x):
    return Rect(x, 600, 300, 400)


def run_walk(walk, start, now=0.0):
    """Apply every step the planner asks for, as KWin would; return the final x and outcome."""
    x = start
    assert walk.begin(frame(x), AREA, now)
    for _ in range(40):
        now += 0.15
        step = walk.advance(frame(x), AREA, now)
        if step is not None:
            assert abs(step - x) <= STEP
            x = step
        if not walk.active:
            break
    return x, walk.outcome


def test_walk_moves_one_stride_in_small_steps_and_alternates():
    walk = Walk()
    x, outcome = run_walk(walk, 800)
    assert outcome == "completed" and abs(x - 800) == WALK_LENGTH
    assert not walk.begin(frame(x), AREA, 1.0)          # cooldown
    x2, _ = run_walk(walk, x, now=10 + WALK_COOLDOWN)
    assert x2 == 800                                     # came back the other way


def test_walk_turns_around_at_the_edge():
    walk = Walk()
    walk.direction = -1
    x, outcome = run_walk(walk, 0)
    assert outcome == "completed" and x == WALK_LENGTH


def test_a_drag_interrupts_the_walk():
    walk = Walk()
    assert walk.begin(frame(800), AREA, 0)
    assert walk.advance(frame(800), AREA, 0.1) is not None
    assert walk.advance(frame(500), AREA, 0.3) is None
    assert walk.outcome == "interrupted" and not walk.active


def bridge(cls, tmp_path):
    instance = cls()
    instance.directory, instance.pid = tmp_path, 4242
    return instance


def observe(x, **extra):
    return json.dumps({"pid": 4242, "frame": [x, 600, 300, 400], "area": [0, 0, 1920, 1040], **extra})


def test_motion_bridge_answers_godot_walk_requests(tmp_path):
    motion = bridge(MotionBridge, tmp_path)
    assert motion.step(observe(800), 0.0, time.time()) == ""
    assert (tmp_path / "presence").read_text() == "ready"
    (tmp_path / "walk").write_text("walk 7")
    x = json.loads(motion.step(observe(800), 1.0, time.time()))
    assert abs(x - 800) == STEP and not (tmp_path / "walk").exists()
    motion.step(observe(x), 1.15, time.time())
    assert (tmp_path / "status").read_text() == "7 walking"
    assert (tmp_path / "progress").read_text().startswith(f"7 {x - 800:.6f} 0 ")
    assert motion.step(observe(x, dragging=True), 1.3, time.time()) == ""
    assert (tmp_path / "presence").read_text() == "dragging"
    assert (tmp_path / "status").read_text() == "7 interrupted"


def test_motion_bridge_rejects_other_windows_and_stale_requests(tmp_path):
    motion = bridge(MotionBridge, tmp_path)
    with pytest.raises(ValueError):
        motion.step(json.dumps({"pid": 1, "frame": [0, 0, 1, 1], "area": [0, 0, 9, 9]}), 0, time.time())
    request = tmp_path / "walk"
    request.write_text("walk 9")
    os.utime(request, (time.time() - 30, time.time() - 30))
    assert motion.step(observe(800), 0.0, time.time()) == ""
    assert not motion.walk.active


def test_gaze_bridge_writes_the_latest_sample(tmp_path):
    gaze = bridge(GazeBridge, tmp_path)
    gaze.receive("4242 128 -40")
    assert (tmp_path / "sample").read_text() == "1 128 -40"
    with pytest.raises(ValueError):
        gaze.receive("1 0 0")


def test_overrides_combine_window_and_microphone(tmp_path):
    launcher.write_overrides(tmp_path, windowed=True, microphone=True)
    text = (tmp_path / "override.cfg").read_text()
    assert "window/size/transparent=false" in text and "experimental/microphone=true" in text
    launcher.write_overrides(tmp_path / "missing", windowed=False, microphone=False)   # writes nothing


async def test_godot_opens_a_window_outside_wayland(tmp_path, monkeypatch):
    record = tmp_path / "calls.txt"
    fake = tmp_path / "godot"
    fake.write_text(f"#!{sys.executable}\nimport sys, pathlib\n"
                    "project = pathlib.Path(sys.argv[sys.argv.index('--path') + 1])\n"
                    "cfg = (project / 'override.cfg').read_text() if (project / 'override.cfg').exists() else ''\n"
                    f"open({str(record)!r}, 'a').write(' '.join(sys.argv[1:]) + '|' + cfg.replace(chr(10), ';') + chr(10))\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "desktop").mkdir()
    (tmp_path / "desktop" / "project.godot").write_text("")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_SOCKET", raising=False)
    monkeypatch.setenv("ANGELA_MOTION_DIR", "/stale")
    config = make_config(tmp_path, desktop={"godot": str(fake)})
    assert await launcher.run_godot(config, 4000, "token") == 0
    imported, opened = record.read_text().splitlines()
    assert "--import" in imported and "--single-window" in opened and "--display-driver" not in opened
    assert "window/size/borderless=false" in opened


def test_the_pmx_model_is_preferred_and_other_formats_still_load(tmp_path):
    config = make_config(tmp_path)
    assert launcher.avatar_file(config) is None
    vrm = tmp_path / "local_assets" / "Angela-Balzac.vrm"
    vrm.parent.mkdir(parents=True)
    vrm.write_bytes(b"vrm")
    assert launcher.avatar_file(config) == vrm
    moved = tmp_path / "assets/characters/Angela-Balzac.vrm"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"new")
    assert launcher.avatar_file(config) == moved
    pmx = tmp_path / launcher.ANGELA_PMX
    pmx.parent.mkdir(parents=True)
    pmx.write_bytes(b"Pmx ")
    assert launcher.avatar_file(config) == pmx
    chosen = tmp_path / "other.PMX"
    chosen.write_bytes(b"Pmx ")
    assert launcher.avatar_file(make_config(tmp_path, desktop={"avatar": "other.PMX"})) == chosen
    (tmp_path / "model.fbx").write_bytes(b"fbx")
    assert launcher.avatar_file(make_config(tmp_path, desktop={"avatar": "model.fbx"})) is None

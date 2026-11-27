import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.integration.test_godot_desktop import ROOT, desktop_project

HERE = Path(__file__).parent


def test_explicit_screen_controls_and_visible_scope(desktop_project):
    command, env = desktop_project
    child = subprocess.run([*command, "--script", str(HERE / "godot_perception_controls.gd")],
                           env=env, capture_output=True, text=True, timeout=12)
    assert child.returncode == 0 and "visible indicator passed" in child.stdout, child.stderr
    assert "ERROR:" not in child.stderr


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "local-vrm"])
def test_production_world_and_planner_to_animator(desktop_project, tmp_path, private_model):
    command, env = desktop_project
    if private_model:
        model = Path(os.environ.get("ANGELA_TEST_VRM", ROOT / "local_assets/Angela-Balzac.vrm"))
        if not model.is_file():
            pytest.skip("Local VRM is not installed")
        env = {**env, "ANGELA_AVATAR_PATH": str(model.resolve())}
    replay = tmp_path / "screen.json"
    subprocess.run([sys.executable, "-m", "services.perception.replay", "--output", str(replay)],
                   check=True, timeout=30)
    source = json.loads(replay.read_text())
    shipped = Path("apps/desktop/playground/presets/screen-exploration.json")
    assert source == json.loads(shipped.read_text()), "Refresh the bundled replay from the seeded production planner"
    assert any(frame["kind"] == "objects" for frame in source["frames"])
    assert any(frame["kind"] == "skill" for frame in source["frames"])
    bad = tmp_path / "invalid.json"
    bad.write_text(json.dumps({"version":1,"frames":[{"at":1,"kind":"skill","data":{
        "id":"a"*32,"skill":"observe","duration":3,"target":{"x":1.5,"y":.4,"display":"SIM-1"}}}]}))
    child = subprocess.run([*command, "--script", str(HERE / "godot_screen_agent.gd"), "--", str(replay), str(bad)],
                           env=env, capture_output=True, text=True, timeout=20)
    assert child.returncode == 0 and "Godot embodied skill passed" in child.stdout, child.stderr
    assert "ERROR:" not in child.stderr
    print(next(line for line in child.stdout.splitlines() if line.startswith("Target-specific gaze")))

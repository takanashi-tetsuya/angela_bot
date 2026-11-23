"""Exercise retargeted masks, smooth transitions, preemption and declarative additions."""
import json
from pathlib import Path
import subprocess

import pytest

from test_godot_desktop import desktop_project  # Shared native Godot import fixture.


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "private-vrm"])
def test_native_motion_layers(desktop_project, tmp_path, private_model):
    command, env = desktop_project
    model = Path(__file__).resolve().parents[2] / "local_assets/Angela-Balzac.vrm"
    if private_model and not model.exists():
        pytest.skip("Install the optional private VRM for this retargeting check")
    motions = []
    for name, duration, priority, angle in [("fixture_hold", 1.8, 20, -80), ("fixture_urgent", 0.65, 85, -35)]:
        motions.append({
            "id": name, "layer": "upper", "states": ["walk"], "priority": priority,
            "duration": duration, "cooldown": 3, "fade": 0.12, "mask": ["rightLowerArm"],
            "tracks": {"rightLowerArm": [[0, angle, 0, 0], [duration, angle, 0, 0]]},
        })
    (tmp_path / "fixture.motion.json").write_text(json.dumps({"version": 1, "motions": motions}))
    env = dict(env, ANGELA_MOTION_LIBRARY_DIR=str(tmp_path), ANGELA_AVATAR_PATH=str(model) if private_model else "")
    script = Path(__file__).with_name("godot_motion_layers_probe.gd")
    run = subprocess.run([*command, "--script", str(script), "--quit-after", "30"], env=env,
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "Native motion layers passed" in run.stdout, run.stdout

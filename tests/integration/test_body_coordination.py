"""Exercise coordinated reach and explicit contacts at three time steps on both actual rigs."""
from pathlib import Path
import subprocess

import pytest

from test_godot_desktop import ROOT, desktop_project


@pytest.mark.parametrize("private", [False, True], ids=["public-glb", "private-vrm"])
def test_target_reach_and_contact_locks(desktop_project, private):
    command, env = desktop_project
    rig = ROOT / ("local_assets/Angela-Balzac.vrm" if private else "assets/characters/placeholder/observatory.glb")
    if not rig.exists():
        pytest.skip("Optional private humanoid VRM not installed")
    result = subprocess.run(
        [*command, "--fixed-fps", "60", "--script", str(Path(__file__).with_name("godot_body_coordination_probe.gd")), "--quit-after", "480"],
        env={**env, "ANGELA_BODY_RIG": str(rig), "ANGELA_AVATAR_PATH": str(rig)}, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    assert "Body coordination passed" in result.stdout, result.stdout


@pytest.mark.parametrize("fps", [30, 60, 144])
def test_pigtail_settling_at_fixed_frame_rates(desktop_project, fps):
    command, env = desktop_project
    rig = ROOT / "local_assets/Angela-Balzac.vrm"
    if not rig.is_file():
        pytest.skip("Optional private spring-rig VRM not installed")
    script = Path(__file__).with_name("godot_spring_settle_probe.gd")
    result = subprocess.run(
        [*command, "--fixed-fps", str(fps), "--script", str(script), "--quit-after", str(18 * fps)],
        env={**env, "ANGELA_AVATAR_PATH": str(rig), "ANGELA_PROBE_FPS": str(fps)},
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    assert "Hair settled:" in result.stdout, result.stdout

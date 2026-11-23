"""Drive the standalone expression UI and inspect the production rig's actual morphs."""

import os
from pathlib import Path
import subprocess

import pytest

from test_godot_desktop import desktop_project


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "local-vrm"])
def test_playground_expression_controls(desktop_project, private_model):
    command, env = desktop_project
    if private_model:
        model = Path(os.getenv("ANGELA_TEST_VRM", Path(__file__).resolve().parents[2] / "local_assets/Angela-Balzac.vrm"))
        if not model.is_file():
            pytest.skip("Private VRM integration model is not installed.")
        env = {**env, "ANGELA_AVATAR_PATH": str(model.resolve())}
    probe = Path(__file__).with_name("godot_playground_expression_probe.gd")
    run = subprocess.run(
        [*command, "--script", str(probe), "--quit-after", "80"],
        env=env, capture_output=True, text=True, timeout=25,
    )
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "Playground expression controls passed" in run.stdout, run.stdout

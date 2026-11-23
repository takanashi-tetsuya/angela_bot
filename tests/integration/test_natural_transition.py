"""Compare matched interruptions of two existing production motions on both target rigs."""
import json
from pathlib import Path
import subprocess

import pytest

from test_godot_desktop import ROOT, desktop_project


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "private-vrm"])
def test_inertial_interruptions(desktop_project, private_model):
    command, env = desktop_project
    private = ROOT / "local_assets/Angela-Balzac.vrm"
    if private_model and not private.exists():
        pytest.skip("Optional private VRM is absent")
    env = {**env, "ANGELA_AVATAR_PATH": str(private) if private_model else ""}
    script = Path(__file__).with_name("godot_transition_probe.gd")
    run = subprocess.run([*command, "--script", str(script)], env=env, text=True,
                         capture_output=True, timeout=100)
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    trials = json.loads(next(line[12:] for line in run.stdout.splitlines() if line.startswith("TRANSITIONS ")))
    assert len(trials) == 18
    for legacy, inertial in zip(trials[::2], trials[1::2]):
        assert inertial["latency_s"] <= 1.001 / inertial["fps"] < legacy["latency_s"]
        assert inertial["max_accel_deg_s2"] < legacy["max_accel_deg_s2"], (legacy, inertial)
        assert inertial["max_step_deg"] < 620 / inertial["fps"]

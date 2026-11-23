"""Acceptance replay reads the visible pose from the production skeleton."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from test_godot_desktop import ROOT, desktop_project

HERE = Path(__file__).parent


@pytest.mark.parametrize("fps", [30, 60, 144])
def test_interruptions_and_speech_on_final_pose(desktop_project, fps):
    command, env = desktop_project
    vrm = Path(os.getenv("ANGELA_TEST_VRM", ROOT / "local_assets/Angela-Balzac.vrm"))
    result = subprocess.run(
        [*command, "--fixed-fps", str(fps), "--script", str(HERE / "godot_motion_quality_probe.gd")],
        env=dict(env, ANGELA_QUALITY_FPS=str(fps), ANGELA_QUALITY_MODE="inertial",
                 ANGELA_QUALITY_TIMING_ONLY="0", ANGELA_QUALITY_TRACE="",
                 ANGELA_QUALITY_CASES="A,B,C_early,C,C_late,D,E",
                 ANGELA_AVATAR_PATH=str(vrm.resolve()) if vrm.is_file() else ""),
        capture_output=True, text=True, timeout=100,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("QUALITY_REPORT "))
    cases = json.loads(line.removeprefix("QUALITY_REPORT "))
    assert set(cases) == {"A", "B", "C_early", "C", "C_late", "D", "E"}
    for name, case in cases.items():
        assert case["samples"] == case["frames"] > 0, name
        assert all(event["accepted"] for event in case["events"]), name
        assert case["peak"]["writer_conflicts"] == 0, name
        assert case["peak"]["rom_excess_deg"] < 3, name
        if "rightFoot" in case["observed_bones"]:
            assert case["peak"]["foot_drift_cm"] < 2, name
        if name.startswith("C"):
            # An old native OneShot timer resurfaced more than a second after redirection.
            # It produced a 95-degree frame, even though both commands returned success.
            assert case["peak"]["step_deg"] < 28, (name, case["worst_time_s"])
            assert case["gesture_exposure"]["fold_arms"]["max_weight"] > 0.5
            if vrm.is_file() and vrm.resolve() == (ROOT / "local_assets/Angela-Balzac.vrm").resolve():
                hold = case["hand_holds"]["fold_arms"]
                assert hold["mean_signed_gap_shoulders"] < 0
                assert hold["mean_height_torso"] > 0.8
        elif name == "D":
            assert len(case["events"]) == 5
            assert {event["value"] for event in case["events"]} <= case["gesture_exposure"].keys()
    assert cases["E"]["simulated_s"] == pytest.approx(65, abs=1/fps)


def test_faults_are_visible_to_quality_observer(desktop_project):
    command, env = desktop_project
    result = subprocess.run(
        [*command, "--script", str(HERE / "godot_quality_diagnostics_probe.gd"), "--quit-after", "60"],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    assert "Injected quality faults detected" in result.stdout


def test_replay_starts_with_a_fresh_rig(desktop_project):
    command, env = desktop_project
    result = subprocess.run(
        [*command, "--fixed-fps", "60", "--script", str(HERE / "godot_quality_replay_probe.gd"),
         "--quit-after", "45"],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    assert "Quality sequence recreated production avatar" in result.stdout

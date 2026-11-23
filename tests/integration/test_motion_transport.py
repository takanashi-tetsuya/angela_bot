"""Verify live playback and blending at the production skeleton, independently of the UI."""
from pathlib import Path
import subprocess

from test_godot_desktop import desktop_project


def test_motion_transport_and_strength(desktop_project):
    command, env = desktop_project
    script = Path(__file__).with_name("godot_motion_transport_probe.gd")
    result = subprocess.run(
        [*command, "--script", str(script), "--quit-after", "60"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    assert "Motion transport and blend weights passed" in result.stdout, result.stdout

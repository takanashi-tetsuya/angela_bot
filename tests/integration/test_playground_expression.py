"""Drive the standalone expression UI and inspect the production rig's actual morphs."""

from pathlib import Path
import subprocess

from test_godot_desktop import avatar_project, desktop_project


def test_playground_expression_controls(avatar_project):
    command, env = avatar_project
    probe = Path(__file__).with_name("godot_playground_expression_probe.gd")
    run = subprocess.run(
        [*command, "--script", str(probe), "--quit-after", "80"],
        env=env, capture_output=True, text=True, timeout=25,
    )
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "Playground expression controls passed" in run.stdout, run.stdout

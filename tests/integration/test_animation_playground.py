"""Exercise the offline entry point and the actual scene containing both P1 panels."""
import json
from pathlib import Path
import subprocess
import sys

from test_godot_desktop import desktop_project


def test_animation_playground_controls(desktop_project, tmp_path):
    command, env = desktop_project
    motion = {"id": "fixture_stance", "layer": "base", "duration": 1.0,
              "tracks": {"head": [[0, 0, 0, 0], [1, 0, 8, 0]]}}
    (tmp_path / "external.motion.json").write_text(json.dumps({"version": 1, "motions": [motion]}))
    probe = Path(__file__).with_name("godot_playground_probe.gd")
    run = subprocess.run([*command, "--script", str(probe), "--quit-after", "90"],
                         env={**env, "ANGELA_MOTION_LIBRARY_DIR": str(tmp_path)},
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "Offline Playground controls passed" in run.stdout


def test_playground_launch_without_backend_imports(desktop_project):
    command, env = desktop_project
    # A clean interpreter forbids imports before either launcher or subprocess starts.
    entry = """
import sys
class NoBackend:
    def find_spec(self, fullname, path, target=None):
        if fullname == 'services' or fullname.startswith('services.'):
            raise AssertionError('Offline playground attempted to load ' + fullname)
sys.meta_path.insert(0, NoBackend())
from apps.desktop.launcher import main
sys.exit(main(['--playground', '--headless', '--quit-after', '8']))
"""
    run = subprocess.run([sys.executable, "-c", entry], capture_output=True, text=True, timeout=60,
                         env={**env, "GODOT_BIN": command[0], "ANGELA_DESKTOP_TOKEN": "unrelated-session"})
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "Animation Playground: " in run.stdout

"""Check the actual Godot settings and native capabilities built for each desktop mode."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from apps.desktop.launcher import enable_experimental_microphone, find_godot
from apps.desktop.wayland_input import prepare_input_region


@pytest.mark.parametrize("experimental", [False, True], ids=["standard", "experimental"])
def test_capture_driver_and_native_detector_require_opt_in(tmp_path, experimental):
    engine = find_godot(os.getenv("GODOT_BIN"))
    if not engine or sys.platform != "linux" or not shutil.which("c++"):
        pytest.skip("Requires the native Linux desktop build environment")
    shutil.copy(Path(__file__).resolve().parents[2] / "apps/desktop/project.godot", tmp_path)
    if experimental:
        enable_experimental_microphone(tmp_path)
    prepare_input_region(engine, tmp_path, experimental_microphone=experimental)

    probe = tmp_path / "profile.gd"
    probe.write_text(
        'extends SceneTree\nfunc _initialize():\n'
        '    print("INPUT ", ProjectSettings.get_setting("angela/experimental/microphone"), " ", '
        'ProjectSettings.get_setting("audio/driver/enable_input"), " ", ClassDB.class_exists("AngelaSpeechVad"))\n'
        '    print("WAYLAND ", ClassDB.class_exists("AngelaWaylandInput"))\n'
        '    quit()\n'
    )
    result = subprocess.run(
        [engine, "--headless", "--path", tmp_path, "--script", probe],
        env={**os.environ, "XDG_DATA_HOME": str(tmp_path)}, capture_output=True, text=True, timeout=20, check=True,
    )
    assert "INPUT " + " ".join([str(experimental).lower()] * 3) in result.stdout, result
    assert "WAYLAND true" in result.stdout, result

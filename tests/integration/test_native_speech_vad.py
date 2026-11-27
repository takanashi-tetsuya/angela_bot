"""Exercise the packaged Godot extension with synthetic PCM on a headless display."""
from ctypes.util import find_library
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from apps.desktop.launcher import find_godot
from apps.desktop.wayland_input import prepare_input_region
from services.voice import find_executable


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    engine = find_godot(os.environ.get("GODOT_BIN"))
    if not engine or not sys.platform.startswith("linux") or not shutil.which("c++"):
        pytest.skip("Requires Linux, Godot and a C++ compiler")
    work = tmp_path_factory.mktemp("vad")
    (work / "project.godot").write_text('config_version=5\n[application]\nconfig/name="VAD test"\n')
    prepare_input_region(engine, work, experimental_microphone=True)
    script = Path(__file__).with_name("godot_native_vad_probe.gd")

    def run(paths, **env):
        result = subprocess.run(
            [engine, "--headless", "--path", work, "--script", script, "--", *paths],
            env={**os.environ, "XDG_DATA_HOME": str(work), **env}, check=True,
            capture_output=True, text=True, timeout=15,
        )
        assert "SCRIPT ERROR" not in result.stderr, result.stderr
        rows = {name: tuple(map(int, counts.split())) for name, counts in
                re.findall(r"^VAD (\S+) ([\d ]+)$", result.stdout, re.MULTILINE)}
        return rows, int(re.search(r"^AFTER_RESET (-?\d+)$", result.stdout, re.MULTILINE)[1])

    return run


def test_loud_fan_speech_and_endpoint(tmp_path, probe):
    if find_library("webrtc-audio-processing-1") != "libwebrtc-audio-processing-1.so.3":
        pytest.skip("Optional WebRTC VAD ABI is unavailable")
    try:
        espeak, ffmpeg = find_executable("espeak-ng"), find_executable("ffmpeg")
    except FileNotFoundError as exc:
        pytest.skip(str(exc))
    import numpy as np
    # A profiled fan at a level that previously kept the RMS-only microphone open.
    rng = np.random.default_rng(714)
    white = rng.normal(size=16000 * 3)
    fan = np.convolve(white, np.ones(65) / 65, "same")
    floor = fan / fan.std() + .22 * white
    floor *= .041 / floor.std()
    noise = (floor * 32767).astype("<i2")
    background = tmp_path / "fan"
    background.write_bytes(noise.tobytes())
    statement = tmp_path / "question.wav"
    subprocess.run([espeak, "-v", "cmn", "-w", statement, "你好，你能听见我说话吗？"], check=True, timeout=10)
    raw = subprocess.check_output([ffmpeg, "-loglevel", "error", "-i", statement, "-f", "s16le",
                                   "-ar", "16000", "-ac", "1", "-"], timeout=10)
    voice = np.frombuffer(raw, dtype="<i2").astype(np.int32)
    mixed = np.clip(voice + np.resize(noise, len(voice)), -32768, 32767).astype("<i2")
    question = tmp_path / "near_end"
    question.write_bytes(mixed.tobytes())
    settled = tmp_path / "after_speech"
    settled.write_bytes(background.read_bytes())
    rows, reset = probe([background, question, settled])
    # The final three seconds of fan should be classified as noise after hangover.
    assert rows["fan"][1] >= 140 and rows["fan"][2] == 0, rows
    assert rows["after_speech"][1] >= 140 and rows["after_speech"][2] == 0, rows
    assert rows["near_end"][0] >= 25 and rows["near_end"][2] == 0, rows
    assert reset == 0

    # Check a quiet voice in a quiet room after the classification gain adjustment.
    voice = voice[:len(voice) // 320 * 320].reshape(-1, 320)
    peak_rms = np.sqrt(np.mean((voice / 32768.) ** 2, axis=1)).max()
    soft = tmp_path / "quiet_voice"
    soft.write_bytes((voice * (.010 / peak_rms)).astype("<i2").tobytes())
    quiet, _ = probe([soft])
    assert quiet["quiet_voice"][0] >= 35, quiet


def test_missing_optional_vad_keeps_extension_usable(tmp_path, probe):
    # Stand in for an installation without the optional symbols, without touching system libraries.
    subprocess.run(["cc", "-x", "c", "-shared", "-fPIC", "-", "-o",
                    tmp_path / "libwebrtc-audio-processing-1.so.3"], input=b"int placeholder;", check=True)
    pcm = tmp_path / "silence"
    pcm.write_bytes(bytes(640 * 3))
    rows, reset = probe([pcm], LD_LIBRARY_PATH=str(tmp_path))
    assert rows["silence"] == (0, 0, 3) and reset == -1

"""Exercise the collapsed pet's mic and speakers without touching a physical audio device."""
from array import array
from contextlib import ExitStack
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from apps.desktop.launcher import find_godot
from services.voice import find_executable

ROOT = Path(__file__).resolve().parents[2]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def wait_for(predicate, timeout, detail):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError(detail())


def run_audio_session(work, engine, model):
    assert Path(os.environ["XDG_RUNTIME_DIR"]) == work / "run"
    assert os.environ["PULSE_SERVER"] == "unix:" + str(work / "run/pulse/native")
    project = work / "project"
    shutil.copytree(ROOT / "apps/desktop", project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    subprocess.run([engine, "--headless", "--path", project, "--import"], check=True, capture_output=True, timeout=45)
    # The server has a pair of test sinks and a virtual microphone fed by the first.
    # The policy-only WirePlumber profile never enumerates ALSA or Bluetooth hardware.
    with ExitStack() as stack:
        def start(name, argv, *, output=None, env=None):
            log = stack.enter_context((work / (name + ".log")).open("wb"))
            proc = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log if output is None else output, stderr=log)
            stack.callback(stop, proc)
            return proc

        def ctl(*commands):
            return subprocess.check_output(["pactl", *commands], text=True, timeout=3)

        start("pipewire", ["pipewire"])
        wait_for(lambda: (work / "run/pipewire-0").is_socket(), 6, lambda: "Private PipeWire did not start")
        start("policy", ["wireplumber", "--profile", "policy"])
        start("pulse", ["pipewire-pulse"])
        wait_for(lambda: (work / "run/pulse/native").is_socket(), 6, lambda: "Private Pulse server did not start")
        for name in ("test_mic", "test_speaker"):
            ctl("load-module", "module-null-sink", "sink_name=" + name)
        ctl("load-module", "module-remap-source", "master=test_mic.monitor", "source_name=test_input")
        ctl("set-default-sink", "test_speaker")
        ctl("set-default-source", "test_input")
        assert set(line.split("\t")[1] for line in ctl("list", "short", "sources").splitlines()) == {
            "test_input", "test_mic.monitor", "test_speaker.monitor"}

        speech = work / "fixture.wav"
        subprocess.run([find_executable("espeak-ng"), "-v", "cmn", "-s", "145", "-w", speech, "你好，你叫什么名字？"],
                       check=True, timeout=10)
        env = dict(os.environ, ANGELA_WHISPER_MODEL=str(model), ANGELA_DESKTOP_TOKEN="private-audio-test")
        # Let the kernel choose the server's port.
        start("core", [sys.executable, "-u", "-m", "services.core.agent", "--mock", "--port", "0"], env=env)

        def core_port():
            match = re.search(r"127\.0\.0\.1:(\d+)", (work / "core.log").read_text())
            return match[1] if match else None

        wait_for(core_port, 12, lambda: (work / "core.log").read_text()[-1000:])
        env["ANGELA_DESKTOP_PORT"] = core_port()

        out = stack.enter_context((work / "speaker.pcm").open("wb"))
        monitor = start("monitor", ["parec", "--device=test_speaker.monitor", "--raw", "--format=s16le",
                                    "--rate=16000", "--channels=1"], output=out)
        godot = start("godot", [engine, "--path", project, "--display-driver", "headless", "--audio-driver",
                                "PulseAudio", "--script", Path(__file__).with_name("godot_voice_devices.gd")], env=env)
        log_path = work / "godot.log"
        wait_for(lambda: "DEVICE_UI_READY" in log_path.read_text(), 20, lambda: log_path.read_text()[-1600:])

        def mic_open():
            source = next(row.split("\t")[0] for row in ctl("list", "short", "sources").splitlines()
                          if row.split("\t")[1] == "test_input")
            return any(row.split("\t")[1] == source for row in ctl("list", "short", "source-outputs").splitlines())

        assert not mic_open()
        (work / "click").touch()
        wait_for(mic_open, 6, lambda: "Godot did not open the virtual microphone: " + log_path.read_text())
        wait_for(lambda: "DEVICE_SILENCE" in log_path.read_text(), 8, log_path.read_text)
        for expected in ("DEVICE_NEXT_TURN", "DEVICE_MIC_CLOSED"):
            subprocess.run(["paplay", "--device=test_mic", speech], timeout=12, check=True)
            wait_for(lambda: expected in log_path.read_text(), 36, log_path.read_text)
        wait_for(lambda: not mic_open(), 3, lambda: "Capture continued after switching off the microphone")
        (work / "finish").touch()
        godot.wait(timeout=5)
        stop(monitor)
        log_text = log_path.read_text()
        assert godot.returncode == 0 and log_text.count("DEVICE_TRANSCRIPT ") == 2 and "ERROR:" not in log_text, log_text
        samples = array("h")
        samples.frombytes((work / "speaker.pcm").read_bytes())
        if sys.byteorder != "little":
            samples.byteswap()
        assert sum(abs(x) > 128 for x in samples) > 800, "No synthesized reply reached the output device"


@pytest.mark.skipif(os.getenv("ANGELA_TEST_VOICE_DEVICES") != "1", reason="Requires private PipeWire and a multilingual ASR model")
def test_continuous_voice_via_microphone_and_speaker():
    engine = find_godot(os.getenv("GODOT_BIN"))
    model = Path(os.environ.get("ANGELA_WHISPER_MODEL", ROOT / "data/models/whisper/ggml-small-q5_1.bin")).resolve()
    assert engine and model.is_file()
    for name in ("dbus-run-session", "pipewire", "wireplumber", "pipewire-pulse", "pactl", "paplay", "parec"):
        assert shutil.which(name), name
    with tempfile.TemporaryDirectory(prefix="angela-pcm-", dir="/tmp") as directory:
        work = Path(directory)
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1",
               "ANGELA_HOME": str(work), "PULSE_SERVER": "unix:" + str(work / "run/pulse/native")}
        for key, value in (("HOME", "home"), ("XDG_RUNTIME_DIR", "run"), ("XDG_CONFIG_HOME", "config"),
                           ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")):
            (work / value).mkdir(mode=0o700)
            env[key] = str(work / value)
        run = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, str(work), engine, str(model)],
                             cwd=work, env=env, capture_output=True, timeout=100)
        assert run.returncode == 0, run.stderr.decode(errors="replace")[-2500:]


if __name__ == "__main__":
    run_audio_session(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))

"""Exercise normal output and opt-in microphone input on a private PipeWire server."""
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
import wave

import pytest

from apps.desktop.launcher import avatar_path, find_godot
from services.voice import find_executable

ROOT = Path(__file__).resolve().parents[2]


def room_noise(work):
    """Synthetic fan / room floor near the measured 0.032–0.056 short-frame RMS."""
    import numpy as np
    rate = 16000
    rng = np.random.default_rng(714)
    t = np.arange(rate * 90) / rate
    white = rng.normal(size=t.size)
    fan = np.convolve(white, np.ones(65) / 65, "same")
    noise = fan / fan.std() + .22 * white + .35 * np.sin(2 * np.pi * 85 * t)
    noise *= (.041 / noise.std()) * (1 + .18 * np.sin(2 * np.pi * .7 * t))
    path = work / "background.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes((np.clip(noise, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def share_voice_weights(work, *, direct=False):
    voice = ("local_assets/voice/luna-emotion-v1",) if direct else (".cache/rvc", "local_assets/voice/luna")
    for directory in (".cache/voice/qwen3-tts", *voice):
        target = work / directory
        target.parent.mkdir(exist_ok=True, parents=True)
        target.symlink_to(ROOT / directory, target_is_directory=True)


def live_core_environment(work, environment):
    """Give only Core access to configured model endpoints; keep all conversation state temporary."""
    from dotenv import dotenv_values
    settings = {**dotenv_values(ROOT / ".env", interpolate=False),
                **dotenv_values(ROOT / "services/core/chatbot/.env", interpolate=False), **os.environ}
    env = environment.copy()
    for key in ("OPENAI_API_KEY", "SILICONFLOW_API_KEY", "AEVNEMA_CREDENTIAL_PROVIDER", "AEVNEMA_SOCIAL_REASONING"):
        if settings.get(key):
            env[key] = settings[key]
    if settings.get("AEVNEMA_CREDENTIAL_CONFIG"):
        env["AEVNEMA_CREDENTIAL_CONFIG"] = str(ROOT / settings["AEVNEMA_CREDENTIAL_CONFIG"])
    # Share installed weights, never the desktop's conversation/memory databases.
    share_voice_weights(work)
    env.update(ANGELA_TTS_BACKEND="qwen-luna", ANGELA_QWEN_DEVICE="cuda",
               SENNMEM_PQ16_MODEL=str(ROOT / "data/models/bge-m3/bge-m3-FP16.gguf"))
    return env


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


def run_audio_session(work, engine, model=None):
    assert Path(os.environ["XDG_RUNTIME_DIR"]) == work / "run"
    assert os.environ["PULSE_SERVER"] == "unix:" + str(work / "run/pulse/native")
    project = work / "project"
    shutil.copytree(ROOT / "apps/desktop", project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    noise_mode = os.environ.get("ANGELA_TEST_VOICE_NOISE")
    noisy = noise_mode in {"1", "step"}
    if model is not None:
        from apps.desktop.launcher import enable_experimental_microphone
        from apps.desktop.wayland_input import prepare_input_region
        enable_experimental_microphone(project)
        if noisy:
            prepare_input_region(engine, project, experimental_microphone=True)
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
        ctl("set-default-sink", "test_speaker")
        sources = {"test_mic.monitor", "test_speaker.monitor"}
        if model is None:
            ctl("set-default-source", "test_mic.monitor")
        else:
            ctl("load-module", "module-remap-source", "master=test_mic.monitor", "source_name=test_input")
            sources.add("test_input")
            ctl("set-default-source", "test_input")
        assert {line.split("\t")[1] for line in ctl("list", "short", "sources").splitlines()} == sources

        env = dict(os.environ, ANGELA_DESKTOP_TOKEN="private-audio-test")
        real = model is not None and os.getenv("ANGELA_TEST_VOICE_CONVERSATION") == "1"
        core_env = live_core_environment(work, env) if real else env
        mode = [] if real else ["--mock"]
        if model is None:
            profile_mode = os.getenv("ANGELA_TEST_VOICE_OUTPUT")
            if profile_mode == "1":
                core_env["ANGELA_TTS_BACKEND"] = "system"
            elif profile_mode == "custom":
                engine_path = work / ".cache/voice/qwen3-tts"
                engine_path.parent.mkdir(parents=True)
                engine_path.symlink_to(ROOT / ".cache/voice/qwen3-tts", target_is_directory=True)
                core_env["ANGELA_TTS_BACKEND"] = "qwen-custom"
            elif profile_mode in {"luna", "direct"}:
                share_voice_weights(work, direct=profile_mode == "direct")
                profile = "local_assets/voice/profile.toml"
                shutil.copyfile(ROOT / profile, work / profile)
                core_env["ANGELA_TTS_BACKEND"] = "qwen-luna-direct" if profile_mode == "direct" else "qwen-luna"
        else:
            core_env["ANGELA_WHISPER_MODEL"] = str(model)
            mode.append("--experimental-microphone")
            # A delayed copy of playback competes with a separate near-end speaker.
            ctl("load-module", "module-loopback", "source=test_speaker.monitor", "sink=test_mic", "latency_msec=45")
            questions = ("你好，你叫什么名字？", "你好，你能听见我的声音吗？")
            for index, question in enumerate(questions, 1):
                subprocess.run([find_executable("espeak-ng"), "-v", "cmn", "-s", "145", "-w",
                                work / f"question-{index}.wav", question], check=True, timeout=10)
        start("core", [sys.executable, "-u", "-m", "services.core.agent", *mode, "--port", "0"], env=core_env)

        def core_port():
            match = re.search(r"127\.0\.0\.1:(\d+)", (work / "core.log").read_text())
            return match[1] if match else None

        wait_for(core_port, 12, lambda: (work / "core.log").read_text()[-1000:])
        env["ANGELA_DESKTOP_PORT"] = core_port()

        if model is None:
            # A subscription captures even brief source opens between polls. First
            # synchronize on this test's own speaker monitor, before starting Godot.
            events = start("subscriptions", ["stdbuf", "-oL", "pactl", "subscribe"])
            def subscribed():
                ctl("info")  # Opening/closing this control client produces a harmless subscription event.
                return "on client #" in (work / "subscriptions.log").read_text()
            wait_for(subscribed, 3, lambda: "Subscription not ready")
        out = stack.enter_context((work / "speaker.pcm").open("wb"))
        monitor = start("monitor", ["parec", "--device=test_speaker.monitor", "--raw", "--format=s16le",
                                    "--latency-msec=20", "--process-time-msec=10",
                                    "--rate=16000", "--channels=1"], output=out)
        if model is None:
            output_only_session(work, env, engine, project, start, ctl, events, monitor)
            return
        godot = start("godot", [engine, "--path", project, "--display-driver", "headless", "--audio-driver",
                                "PulseAudio", "--script", Path(__file__).with_name("godot_voice_devices.gd")], env=env)
        log_path = work / "godot.log"
        wait_for(lambda: "DEVICE_UI_READY" in log_path.read_text(), 20, lambda: log_path.read_text()[-1600:])

        def mic_open():
            source = next(row.split("\t")[0] for row in ctl("list", "short", "sources").splitlines()
                          if row.split("\t")[1] == "test_input")
            return any(row.split("\t")[1] == source for row in ctl("list", "short", "source-outputs").splitlines())

        assert not mic_open()
        if noise_mode == "1":
            start("background", ["paplay", "--device=test_mic", room_noise(work)])
        (work / "click").touch()
        wait_for(mic_open, 6, lambda: "Godot did not open the virtual microphone: " + log_path.read_text())
        if noise_mode != "1":
            wait_for(lambda: "DEVICE_SILENCE" in log_path.read_text(), 8, log_path.read_text)
        if noise_mode == "step":
            start("background", ["paplay", "--device=test_mic", room_noise(work)])
        if noisy:
            time.sleep(1.5)
            assert "DEVICE_STATUS 在聽" not in log_path.read_text(), log_path.read_text()
        first_volume = 65536 if noisy else 21504
        for turn, (volume, expected) in enumerate(((first_volume, "DEVICE_NEXT_TURN"), (65536, "DEVICE_MIC_CLOSED")), 1):
            # The first question peaks around -40 dBFS RMS in 20 ms blocks. The
            # second uses full level so that it competes with loudspeaker echo.
            subprocess.run(["paplay", "--device=test_mic", f"--volume={volume}", work / f"question-{turn}.wav"],
                           timeout=12, check=True)
            # The second input interrupts a real reply. Wait for this turn's
            # playback marker before inspecting the sink to exclude previous audio.
            wait_for(lambda: log_path.read_text().count("DEVICE_TRANSCRIPT ") >= turn, 45, log_path.read_text)
            endpoint = int(re.findall(r"DEVICE_ENDPOINT (\d+)", log_path.read_text())[-1])
            with (work / "speaker.pcm").open("rb") as stream:
                # Include the preceding 100ms since markers are polled every 100ms.
                stream.seek(max(0, (work / "speaker.pcm").stat().st_size - 3200))
                loud_samples = 0

                def heard_reply():
                    nonlocal loud_samples
                    data = array("h")
                    data.frombytes(stream.read())
                    if sys.byteorder != "little":
                        data.byteswap()
                    loud_samples += sum(abs(x) > 128 for x in data)
                    return loud_samples > 400

                wait_for(heard_reply, 12, lambda: f"Turn {turn} speaker had {loud_samples} voiced samples.\n" + log_path.read_text())
            print(f"Turn {turn} endpoint to detected speaker signal: {round(time.time()*1000) - endpoint} ms")
            (work / f"heard-{turn}").touch()
            wait_for(lambda: godot.poll() is not None or expected in log_path.read_text(), 36, log_path.read_text)
            assert expected in log_path.read_text(), log_path.read_text()
        wait_for(lambda: not mic_open(), 3, lambda: "Capture continued after switching off the microphone")
        (work / "finish").touch()
        godot.wait(timeout=5)
        stop(monitor)
        log_text = log_path.read_text()
        assert godot.returncode == 0 and log_text.count("DEVICE_TRANSCRIPT ") == 2 and "ERROR:" not in log_text, log_text
        first, second = re.findall(r"^DEVICE_TRANSCRIPT (.+)$", log_text, flags=re.MULTILINE)
        assert any(word in first for word in ("叫", "名")), log_text
        assert any(word in second for word in ("听", "聽", "声", "聲")), log_text
        assert "DEVICE_DUPLEX_INTERRUPT" in log_text, log_text
        timings = re.findall(r"DEVICE_TURN onset=(\d+) final=(\d+) transcript=(\d+) playing=(\d+) peak=([\d.]+)", log_text)
        assert len(timings) == 2, log_text
        replies = re.findall(r"DEVICE_REPLY_TEXT (\d+)", log_text)
        assert len(replies) == 2, log_text
        for number, (onset, final, transcript_at, playing, peak) in enumerate(timings, 1):
            reply_at = int(replies[number - 1])
            assert int(onset) < int(final) <= int(transcript_at) <= reply_at <= int(playing)
            if number == 1 and not noisy:
                assert 0.001 < float(peak) < 0.014, peak
            provider = "configured chat + Qwen/Luna" if real else "mock chat + system voice"
            print(f"Virtual microphone turn {number}: input peak RMS {peak}, end to transcript "
                  f"{int(transcript_at)-int(final)} ms, end to first reply text {reply_at-int(final)} ms, "
                  f"end to {provider} playback {int(playing)-int(final)} ms")
        assert re.search(r"DEVICE_CAPTION [^\n]*[ぁ-んァ-ヶ]", log_text), log_text
        samples = array("h")
        samples.frombytes((work / "speaker.pcm").read_bytes())
        if sys.byteorder != "little":
            samples.byteswap()
        assert sum(abs(x) > 128 for x in samples) > 800, "No synthesized reply reached the output device"


def output_only_session(work, env, engine, project, start, ctl, events, monitor):
    subscriptions = work / "subscriptions.log"
    opened = r"Event 'new' on source-output #(\d+)"
    wait_for(lambda: re.search(opened, subscriptions.read_text()), 4, subscriptions.read_text)
    monitor_id = re.search(opened, subscriptions.read_text())[1]
    rows = ctl("list", "short", "source-outputs").splitlines()
    assert len(rows) == 1 and rows[0].split("\t")[0] == monitor_id, (rows, monitor_id)

    probe = Path(__file__).with_name("godot_typed_audio_probe.gd")
    godot = start("godot", [engine, "--path", project, "--display-driver", "headless",
                             "--audio-driver", "PulseAudio", "--script", probe], env=env)
    godot.wait(timeout=95)
    output = (work / "godot.log").read_text()
    assert godot.returncode == 0 and "TYPED_JAPANESE_AUDIO" in output and "ERROR:" not in output, output
    assert events.poll() is None and monitor.poll() is None
    stop(monitor)
    wait_for(lambda: f"Event 'remove' on source-output #{monitor_id}" in subscriptions.read_text(),
             3, subscriptions.read_text)
    assert re.findall(opened, subscriptions.read_text()) == [monitor_id], subscriptions.read_text()
    samples = array("h")
    samples.frombytes((work / "speaker.pcm").read_bytes())
    if sys.byteorder != "little":
        samples.byteswap()
    voiced = sum(abs(sample) > 128 for sample in samples)
    assert voiced > 1600, "No sustained synthesized speech reached the virtual speaker"
    print(output[output.index("TYPED_JAPANESE_AUDIO"):].splitlines()[0], f"voiced_samples={voiced}")


def run_private_device_test(model=None):
    engine = find_godot(os.getenv("GODOT_BIN"))
    assert engine
    for name in ("dbus-run-session", "pipewire", "wireplumber", "pipewire-pulse", "pactl", "paplay", "parec"):
        assert shutil.which(name), name
    with tempfile.TemporaryDirectory(prefix="angela-pcm-", dir="/tmp") as directory:
        work = Path(directory)
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1",
               "ANGELA_HOME": str(work), "PULSE_SERVER": "unix:" + str(work / "run/pulse/native")}
        if avatar := avatar_path(os.getenv("ANGELA_AVATAR_PATH")):
            env["ANGELA_AVATAR_PATH"] = str(avatar)
        for option in ("ANGELA_TEST_VOICE_CONVERSATION", "ANGELA_TEST_VOICE_NOISE"):
            if os.getenv(option) in {"1", "step"}:
                env[option] = os.environ[option]
        if model is None:
            env["ANGELA_TEST_VOICE_OUTPUT"] = os.environ["ANGELA_TEST_VOICE_OUTPUT"]
            if env["ANGELA_TEST_VOICE_OUTPUT"] == "stellar":
                from services.voice.stellar import model_dir
                pack = work / "local_assets/voice/stellar"
                pack.parent.mkdir(parents=True)
                pack.symlink_to(model_dir(), target_is_directory=True)
            elif env["ANGELA_TEST_VOICE_OUTPUT"] == "custom":
                from services.voice.qwen import custom_voice_paths
                from services.voice.settings import option

                weights, speaker = custom_voice_paths()
                env.update(ANGELA_QWEN_CUSTOM_MODEL=str(weights), ANGELA_QWEN_CUSTOM_SPEAKER=str(speaker),
                           ANGELA_QWEN_DEVICE=option("qwen_device", "ANGELA_QWEN_DEVICE", "cpu"))
        for key, value in (("HOME", "home"), ("XDG_RUNTIME_DIR", "run"), ("XDG_CONFIG_HOME", "config"),
                           ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")):
            (work / value).mkdir(mode=0o700)
            env[key] = str(work / value)
        args = [str(model)] if model is not None else []
        run = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, str(work), engine, *args],
                             cwd=work, env=env, capture_output=True, timeout=150)
        assert run.returncode == 0, (run.stdout + run.stderr).decode(errors="replace")[-3500:]
        print(run.stdout.decode())


@pytest.mark.skipif(os.getenv("ANGELA_TEST_VOICE_OUTPUT") not in {"1", "luna", "direct", "custom", "stellar"}, reason="Requires private PipeWire")
def test_typed_reply_has_japanese_audio_caption_and_mouth_without_capture():
    run_private_device_test()


@pytest.mark.skipif(os.getenv("ANGELA_TEST_VOICE_DEVICES") != "1", reason="Requires private PipeWire and a multilingual ASR model")
def test_continuous_voice_via_microphone_and_speaker():
    model = Path(os.environ.get("ANGELA_WHISPER_MODEL", ROOT / "data/models/whisper/ggml-small-q5_1.bin")).resolve()
    assert model.is_file()
    run_private_device_test(model)


if __name__ == "__main__":
    run_audio_session(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None)

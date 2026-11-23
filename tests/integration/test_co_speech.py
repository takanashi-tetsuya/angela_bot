import asyncio
import json
from pathlib import Path
import subprocess

import pytest
from websockets.asyncio.client import connect

from packages.protocol.events import validate_event
from services.core.desktop_transport import DesktopListener
from services.voice.desktop_audio import playback_data
from test_godot_desktop import desktop_project


def test_optional_performance_is_negotiated_on_the_real_transport():
    context = dict(text="こちら。", emotion="happy", intensity=0.7, gaze_target=[0.5, -0.4],
                   marks=[dict(time=0.12, intent="point")])
    payload = dict(epoch=1, rate=24000, length=9600, mouth=[0.2] * 5, performance=context)
    event = {"type": "voice.playback.begin", "payload": payload}
    validate_event(event)
    for invalid in (dict(gaze_target=[1.2, 0]), dict(marks=[dict(time=-1, intent="beat")]),
                    dict(intent="rotate_left_arm"), dict(gesture="../wave"), dict(joints=[12])):
        with pytest.raises(ValueError):
            validate_event({**event, "payload": {**payload, "performance": {**context, **invalid}}})

    async def run():
        async def send_one(_receive, send):
            await send(event)

        server = DesktopListener(send_one, "websocket")
        port = await server.start(0)
        try:
            for header, expected in (("avatar.behavior", False), ("avatar.behavior, speech.performance", True)):
                async with connect(f"ws://127.0.0.1:{port}", proxy=None,
                                   additional_headers={"X-Angela-Features": header}) as peer:
                    body = json.loads(await peer.recv())["payload"]
                    assert ("performance" in body) == expected
                    assert body["mouth"] == payload["mouth"]
        finally:
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize("fps", [30, 60, 144])
@pytest.mark.parametrize("source", ["fixture", "luna"])
def test_stroke_scheduled_on_audible_clock(desktop_project, tmp_path, source, fps):
    command, env = desktop_project
    if source == "luna":
        wav = Path(__file__).resolve().parents[2] / "local_assets/voice/previews/ja-happy.wav"
        if not wav.exists():
            pytest.skip("Optional private Qwen/Luna audition")
        rate, pcm, mouth = playback_data(wav.read_bytes())
        duration = len(pcm) / (2 * rate)
        text, intent = "準備はできたよ。一緒に行こう。", "emphasis"
    else:
        mouth = [0.0] * 75
        mouth[43:51] = [0.18, 0.26, 0.42, 0.86, 0.77, 0.42, 0.23, 0.11]
        duration, text, intent = 3.0, "Why?", "question"
    sample = tmp_path / "speech.json"
    sample.write_text(json.dumps(dict(mouth=mouth, duration=duration, intent=intent,
                                      performance=dict(text=text, emotion="happy", intensity=0.75))))
    script = Path(__file__).with_name("godot_co_speech_probe.gd")
    run = subprocess.run([*command, "--fixed-fps", str(fps), "--script", str(script), "--quit-after", str(7*fps)],
                         env={**env, "ANGELA_TEST_SPEECH_CUE": str(sample), "ANGELA_CUE_FPS": str(fps)},
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0 and "ERROR:" not in run.stderr, run.stderr
    assert "SPEECH_CUE " in run.stdout, run.stdout

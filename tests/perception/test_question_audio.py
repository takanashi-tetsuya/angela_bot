from io import BytesIO
import asyncio
import json
import wave

from scripts import prepare_visual_questions
from services.autonomy.speech import LINES
from services.core.desktop_voice import DesktopVoice, SpokenPassage
from services.core.event_bus import EventBus
from services.voice import question_audio, qwen, rvc


def test_prepared_question_requires_matching_text_voice_and_style(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.setenv("ANGELA_QWEN_DEVICE", "cpu")
    upstream = tmp_path / "rvc"
    monkeypatch.setenv("ANGELA_RVC_ROOT", str(upstream))
    binary, assets, model = tmp_path / "tts", tmp_path, tmp_path / "model"
    monkeypatch.setattr(qwen, "_paths", lambda: (binary, assets, model))
    for path in [binary, *(model / n for n in qwen.MODEL_FILES),
                 *(tmp_path / "local_assets/voice/luna" / n for n in rvc.LUNA_FILES),
                 upstream / "assets/rmvpe/rmvpe.pt", upstream / "infer/cli.py"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"model fixture")
    data = BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 40000, 0, "NONE", ""))
        wav.writeframes(b"\0\1" * 800)
    line = "これは何のグラフ？"
    cached = question_audio.destination(line)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"incomplete")
    assert question_audio.read(line, "qwen-luna", "neutral") is None
    cached.write_bytes(data.getvalue())
    assert question_audio.read(line, "qwen-luna", "neutral") == data.getvalue()
    assert question_audio.read(line, "qwen-luna", "curious") is None
    assert question_audio.read(line, "qwen-luna-direct", "neutral") is None
    assert question_audio.read("違う質問？", "qwen-luna", "neutral") is None
    (model / "model.safetensors").write_bytes(b"replacement model")
    assert question_audio.read(line, "qwen-luna", "neutral") is None


def test_custom_questions_use_selected_model_vector_and_native_rate(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-custom")
    monkeypatch.setenv("ANGELA_QWEN_DEVICE", "cuda")
    binary, model, speaker = tmp_path / "engine", tmp_path / "customvoice", tmp_path / "neutral.bin"
    binary.touch()
    for name in qwen.MODEL_FILES:
        path = model / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"weight fixture")
    speaker.write_bytes(b"\x01" * 4096)
    monkeypatch.setattr(qwen, "_paths", lambda: (binary, tmp_path, tmp_path / "unused-model"))
    monkeypatch.setattr(qwen, "custom_voice_paths", lambda: (model, speaker))
    line = LINES["visual_chart"]
    calls = []

    def wav(rate):
        data = BytesIO()
        with wave.open(data, "wb") as output:
            output.setparams((1, 2, rate, 0, "NONE", ""))
            output.writeframes(b"\x01\x02" * 800)
        return data.getvalue()

    async def synth(text, *, japanese, backend, emotion):
        assert japanese and backend == "qwen-custom" and emotion == "neutral"
        calls.append(text)
        return wav(24000)

    monkeypatch.setattr(prepare_visual_questions.desktop_audio, "synthesize_segment", synth)
    target = question_audio.destination(line, "qwen-custom")
    target.parent.mkdir(parents=True)
    target.write_bytes(wav(40000))
    assert question_audio.read(line, "qwen-custom", "neutral") is None
    asyncio.run(prepare_visual_questions.prepare())
    asyncio.run(prepare_visual_questions.prepare())
    assert calls == [text for key, text in LINES.items() if key.startswith("visual_")]
    assert question_audio.read(line, "qwen-custom", "neutral") == wav(24000)
    assert question_audio.read(line, "qwen-custom", "happy") is None
    assert question_audio.read(line, "qwen-luna", "neutral") is None

    async def desktop_playback():
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        begins = []

        async def receiver(event):
            data = event["payload"]
            if event["type"] == "voice.playback.begin":
                begins.append((data["rate"], data["performance"]["text"]))
            elif event["type"] == "voice.playback.chunk":
                await voice.handle("voice.playback.ack", {"epoch":1, "offset":1600})

        bus.subscribe(receiver)
        try:
            await voice.handle("voice.configure", {"epoch":1, "enabled":True})
            assert await voice.start_performance(SpokenPassage(line, "neutral", .5, visual_question=True))
            assert begins == [(24000, line)]
        finally:
            await voice.close()

    asyncio.run(desktop_playback())
    assert calls.count(line) == 1
    (model / "speech_tokenizer/model.safetensors").write_bytes(b"updated decoder")
    updated = question_audio.destination(line, "qwen-custom")
    assert updated != target
    assert question_audio.read(line, "qwen-custom", "neutral") is None
    speaker.write_bytes(b"\x02" * 4096)
    assert updated != question_audio.destination(line, "qwen-custom")


def test_stellar_questions_follow_the_selected_neutral_recording_and_base(stellar_pack, monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar")
    profiles = stellar_pack / "manifest.json"
    data = BytesIO()
    with wave.open(data, "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\x01\x02" * 800)
    calls = []

    async def synth(text, *, japanese, backend, emotion):
        assert japanese and backend == "stellar" and emotion == "neutral"
        calls.append(text)
        return data.getvalue()

    monkeypatch.setattr(prepare_visual_questions.desktop_audio, "synthesize_segment", synth)
    asyncio.run(prepare_visual_questions.prepare())
    asyncio.run(prepare_visual_questions.prepare())
    assert calls == [text for key, text in LINES.items() if key.startswith("visual_")]
    line = LINES["visual_chart"]
    assert question_audio.read(line, "stellar", "neutral") == data.getvalue()
    assert question_audio.read(line, "stellar", "soft") is None
    for path in [stellar_pack / name for name in ("references/neutral.wav", "base/model.safetensors", "base/config.json")]:
        before = question_audio.destination(line, "stellar")
        path.write_bytes(b"updated fixture")
        assert question_audio.destination(line, "stellar") != before
        assert question_audio.read(line, "stellar", "neutral") is None
    profiles.write_text(json.dumps({"source_style": {"neutral": "unavailable"}}))
    assert question_audio.read(line, "stellar", "neutral") is None

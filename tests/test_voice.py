import asyncio
import base64
import math
import struct

import pytest

from angela.domain import Voice, VoiceOptions
from angela.surfaces.desktop.voice import DesktopVoice
from angela.voice import prepare_clip, speech_clauses
from angela.voice.audio import MAX_CLAUSE, pcm16_wav
from angela.voice.engines import QwenEngine, stellar_style
from angela.voice.live import Utterance


def tone(seconds: float, rate: int = 16000, amplitude: int = 8000, silence: float = 0.0) -> bytes:
    quiet = b"\0\0" * int(rate * silence)
    voiced = b"".join(struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 220 * i / rate)))
                      for i in range(int(rate * seconds)))
    return quiet + voiced + quiet


def test_clauses_split_at_sentences_and_stay_short():
    assert speech_clauses("おはよう。今日はいい天気だね！ …") == ["おはよう。", "今日はいい天気だね！"]
    long = "あ" * 300
    clauses = speech_clauses(long)
    assert "".join(clauses) == long and all(len(c) <= MAX_CLAUSE for c in clauses)
    assert speech_clauses("……！？") == []


def test_prepare_clip_trims_silence_and_closes_the_mouth():
    clip = prepare_clip(pcm16_wav(tone(0.5, silence=1.0), 16000))
    assert clip.rate == 16000 and clip.mouth[-1] == 0.0
    assert 0.5 <= clip.seconds < 1.0
    assert max(clip.mouth) > 0.1


def test_prepare_clip_rejects_stereo():
    import io
    import wave
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((2, 2, 16000, 0, "NONE", "NONE"))
        stream.writeframes(b"\0\0\0\0" * 100)
    with pytest.raises(ValueError):
        prepare_clip(out.getvalue())


def test_stellar_style_maps_desktop_emotions():
    assert stellar_style("relaxed", 0.75) == "soft"
    assert stellar_style("curious", 0.75) == "surprised"
    assert stellar_style("happy", 0.0) == "neutral"


def test_qwen_reports_a_missing_binary(tmp_path):
    engine = QwenEngine(binary=tmp_path / "qwen_tts", assets=tmp_path, model=tmp_path / "model")
    assert engine.problem()


class FakeRecognizer:
    def __init__(self, text="こんにちは"):
        self.text = text
        self.calls = []

    def problem(self):
        return None

    async def recognize(self, pcm, language="auto", *, preview=False):
        self.calls.append((len(pcm), language, preview))
        return self.text


async def test_utterance_collects_chunks_in_order():
    utterance = Utterance(FakeRecognizer(), "ja")
    pcm = tone(0.3)
    utterance.append(0, base64.b64encode(pcm[:4000]).decode())
    with pytest.raises(ValueError):
        utterance.append(0, base64.b64encode(pcm[4000:]).decode())   # wrong offset
    utterance.append(4000, base64.b64encode(pcm[4000:]).decode())
    assert await utterance.finish() == ("こんにちは", True)
    await utterance.close()


class FakeEngine:
    name = "fake"

    def __init__(self):
        self.spoken = []

    def problem(self):
        return None

    def options(self):
        return VoiceOptions(("neutral", "happy", "sad", "angry", "surprised"))

    async def synthesize(self, text, emotion, intensity):
        self.spoken.append((text, emotion, intensity))
        return pcm16_wav(tone(0.2, rate=24000), 24000)


class Client:
    """Records server events and acknowledges audio the way the Godot client does."""

    def __init__(self):
        self.events = []
        self.voice = None
        self.received = 0

    async def broadcast(self, kind, payload):
        self.events.append((kind, payload))
        if kind == "voice.playback.begin":
            self.received = 0
        if kind == "voice.playback.chunk":
            self.received = payload["offset"] + len(base64.b64decode(payload["data"]))
            offset, epoch = self.received, payload["epoch"]
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                self.voice.handle("voice.playback.ack", {"epoch": epoch, "offset": offset})))
        return True

    def kinds(self):
        return [kind for kind, _ in self.events]


async def wait_for(predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_reply_is_read_aloud_clause_by_clause():
    client, engine = Client(), FakeEngine()
    voice = client.voice = DesktopVoice(client.broadcast, engine, None, lambda text: None, lambda: None)
    await voice.handle("voice.configure", {"epoch": 1, "enabled": True, "stream": True})
    await voice.speak("おはよう。元気？", "happy")
    await wait_for(lambda: "voice.playback.done" in client.kinds())
    kinds = client.kinds()
    assert kinds[0] == "voice.playback.reset" and kinds.count("voice.playback.begin") == 2
    assert kinds.count("voice.playback.end") == 2 and kinds[-1] == "voice.playback.done"
    assert all(payload["epoch"] == 1 for _, payload in client.events)
    begin = next(payload for kind, payload in client.events if kind == "voice.playback.begin")
    assert begin["rate"] == 24000 and begin["performance"] == {"text": "おはよう。", "emotion": "happy", "intensity": 0.75}
    assert engine.spoken == [("おはよう。", "happy", 0.75), ("元気？", "happy", 0.75)]


async def test_reading_aloud_without_an_engine_reports_why():
    client = Client()
    voice = client.voice = DesktopVoice(client.broadcast, None, None, lambda text: None, lambda: None)
    await voice.handle("voice.configure", {"epoch": 1, "enabled": True})
    assert client.kinds() == ["voice.error"] and not voice.read_aloud
    await voice.speak("こんにちは", "neutral")
    assert client.kinds() == ["voice.error"]


async def test_microphone_turn_interrupts_and_submits_the_transcript():
    client, submitted, interrupted = Client(), [], []
    recognizer = FakeRecognizer("明日の天気は？")
    voice = client.voice = DesktopVoice(client.broadcast, None, recognizer, submitted.append,
                                        lambda: interrupted.append(True))
    assert voice.greeting() == [("voice.live.supported", {})]
    pcm = tone(0.4)
    await voice.handle("voice.capture.begin", {"epoch": 2, "language": "ja", "stream": True})
    await voice.handle("voice.capture.chunk", {"epoch": 2, "offset": 0, "data": base64.b64encode(pcm).decode()})
    await voice.handle("voice.capture.end", {"epoch": 2})
    await wait_for(lambda: submitted)
    assert submitted == ["明日の天気は？"] and interrupted == [True]
    assert ("voice.transcript", {"epoch": 2, "text": "明日の天気は？"}) in client.events
    assert recognizer.calls[-1][1] == "ja"


async def test_stale_epochs_are_ignored():
    client = Client()
    voice = client.voice = DesktopVoice(client.broadcast, FakeEngine(), None, lambda text: None, lambda: None)
    await voice.handle("voice.configure", {"epoch": 3, "enabled": True})
    await voice.handle("voice.configure", {"epoch": 2, "enabled": False})
    assert voice.read_aloud and voice.epoch == 3


def test_luna_vectors_keep_speaker_length_and_validate_pack(tmp_path):
    from angela.voice.qwen import VECTOR, speaker_vector

    base = VECTOR.pack(1, *([0] * 1023))
    surprised = VECTOR.pack(0, 1, *([0] * 1022))
    (tmp_path / "base.bin").write_bytes(base)
    (tmp_path / "surprised.bin").write_bytes(surprised)
    assert speaker_vector(tmp_path, "neutral", 0.75) == base
    assert speaker_vector(tmp_path, "curious", 1) == surprised
    mixed = VECTOR.unpack(speaker_vector(tmp_path, "confused", 0.5))
    assert mixed[:2] == pytest.approx([2 ** -0.5, 2 ** -0.5])
    (tmp_path / "surprised.bin").write_bytes(b"bad")
    with pytest.raises(ValueError, match="1024"):
        speaker_vector(tmp_path, "surprised", 1)


async def test_resident_worker_reuses_model_and_closes_pipes(tmp_path):
    from angela.voice.qwen import QwenWorker

    script = tmp_path / "worker"
    script.write_text("""#!/usr/bin/env python3
import struct, sys
print("ready", flush=True)
while header := sys.stdin.buffer.read(12):
    size, vector, speed = struct.unpack("<IIf", header)
    text = sys.stdin.buffer.read(size)
    sys.stdin.buffer.read(vector)
    payload = b"WAVE" + b" " * 32 + text
    sys.stdout.buffer.write(b"RIFF" + struct.pack("<I", len(payload)) + payload)
    sys.stdout.buffer.flush()
""")
    script.chmod(0o700)
    worker = QwenWorker(script, tmp_path, {})
    proc = await worker.start()
    try:
        for text in ("こんにちは", "元気？"):
            wav = await worker.synthesize(text, bytes(4096), 1.0)
            assert wav.endswith(text.encode())
            assert worker.process is proc
    finally:
        await worker.close()
    assert proc.returncode == 0 and worker.process is None


def test_qwen_proposes_only_usable_pack_styles(tmp_path):
    from angela.voice.engines import QWEN_MODEL_FILES
    from angela.voice.qwen import VECTOR

    for name in QWEN_MODEL_FILES:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("model")
    binary = tmp_path / "qwen_tts"
    binary.touch(mode=0o700)
    (tmp_path / "config.json").write_text('{"talker_config":{"spk_id":{"ryan":3061}}}')
    base = VECTOR.pack(1, *([0] * 1023))
    sad = VECTOR.pack(0, 1, *([0] * 1022))
    (tmp_path / "base.bin").write_bytes(base)
    (tmp_path / "sad.bin").write_bytes(sad)
    (tmp_path / "ryan.bin").write_bytes(sad)
    (tmp_path / "angry.bin").write_bytes(b"broken")
    engine = QwenEngine(binary, tmp_path, tmp_path, tmp_path)
    assert engine.problem() is None
    options = engine.options()
    assert options == VoiceOptions(("neutral", "sad"))
    assert options.select({"voice": "angry"}) is None
    assert options.select({"voice": "../../other"}) is None
    assert options.select({"speaker": "ryan", "voice": "ryan"}) is None
    assert options.select({"voice": "sad", "voice_intensity": 0.4}) == Voice("sad", 0.4)
    for invalid in (None, "nan", [], False, float("nan"), 2, -1):
        assert options.select({"voice": "sad", "voice_intensity": invalid}) == Voice("sad", 0.75)
    output = tmp_path / "out.wav"
    assert "--load-voice" in engine.argv("はい", "sad", 1, output)
    assert (tmp_path / "speaker.bin").read_bytes() == sad
    (tmp_path / "sad.bin").unlink()
    assert engine._speaker("sad", 1) == base
    assert engine.options().styles == ("neutral",)

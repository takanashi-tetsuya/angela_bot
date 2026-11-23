"""One authenticated desktop session's microphone, recognition and spoken reply."""

import asyncio
import base64
import binascii
from contextlib import suppress
from dataclasses import dataclass
import wave

from services.voice import desktop_audio as audio


@dataclass
class SpokenPassage:
    text: str
    emotion: str
    intensity: float


class DesktopVoice:
    def __init__(self, bus, submit_text, cancel_turn):
        self.bus, self.submit_text, self.cancel_turn = bus, submit_text, cancel_turn
        self.enabled = False
        self.epoch = 0
        self._recording = None
        self._capture_language = "ja"
        self._job = None
        self._reply: list[SpokenPassage] = []
        self._reply_length = 0
        self._emotion = "neutral"
        self._intensity = 0.0
        self._awaiting_text = False
        self._truncated = False
        self._japanese = False
        self._ack = asyncio.Event()
        self._expected_ack = None
        bus.subscribe(self._observe)

    async def _stop(self):
        task, self._job = self._job, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._recording = None
        self._reply = []
        self._reply_length = 0
        self._awaiting_text = False
        self._truncated = False
        self._expected_ack = None

    async def close(self):
        self.enabled = False
        await self._stop()

    async def _error(self, message):
        await self.bus.publish("voice.error", epoch=self.epoch, message=message)

    async def handle(self, kind, payload):
        epoch = payload.get("epoch")
        if kind in {"voice.configure", "voice.capture.begin", "voice.interrupt"}:
            if epoch <= self.epoch:
                return
            self.epoch = epoch
            await self._stop()
            self._japanese = False
            if kind == "voice.configure":
                self.enabled = payload["enabled"]
                return
            # Interrupting speech also stops an in-flight model reply before starting the next turn.
            self.enabled = False
            await self.cancel_turn()
            self.enabled = True
            if kind == "voice.capture.begin":
                self._capture_language = payload.get("language", "ja")
                self._recording = bytearray()
            return
        if not self.enabled or epoch != self.epoch:
            return
        if kind == "voice.playback.ack":
            if payload["offset"] == self._expected_ack:
                self._ack.set()
            return
        if kind == "voice.capture.chunk" and self._recording is not None:
            try:
                chunk = base64.b64decode(payload["data"], validate=True)
                if (not chunk or len(chunk) % 2 or len(chunk) > audio.CHUNK_BYTES or
                        payload["offset"] != len(self._recording) or
                        len(self._recording) + len(chunk) > audio.MAX_RECORDING):
                    raise ValueError
            except (ValueError, binascii.Error):
                self._recording = None
                await self._error("錄音格式或長度無效。")
                return
            self._recording.extend(chunk)
        elif kind == "voice.capture.end" and self._recording is not None:
            pcm, self._recording = bytes(self._recording), None
            self._job = asyncio.create_task(self._transcribe(pcm, epoch, self._capture_language))

    async def _transcribe(self, pcm, epoch, language):
        try:
            text = await audio.recognize(pcm, language=language)
        except (OSError, ValueError, TimeoutError):
            await self._error("語音辨識失敗，請確認本機 whisper-cli 與多語模型。")
            return
        if self.epoch != epoch:
            return
        if not text:
            await self._error("未辨識到語音，請再說一次。")
            return
        self._japanese = language == "ja"
        await self.bus.publish("voice.transcript", epoch=epoch, text=text)
        await self.submit_text(text)

    async def _observe(self, event):
        kind, data = event["type"], event["payload"]
        if kind in {"avatar.behavior", "avatar.emotion"}:
            self._emotion = data["emotion"]
            self._intensity = data.get("intensity", 0.0 if self._emotion == "neutral" else 0.75)
            return
        if not self.enabled:
            return
        if kind == "avatar.state" and data["state"] == "thinking":
            # A new text turn can arrive while the preceding voice reply is still playing.
            await self._stop()
            self._awaiting_text = True
            await self.bus.publish("voice.playback.reset", epoch=self.epoch)
        elif kind == "avatar.state" and data["state"] == "idle" and self._awaiting_text:
            self._awaiting_text = False
            # Tool-only and empty turns have no speech.end to release hands-free listening.
            await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=False)
        elif kind == "chat.reply":
            available = audio.MAX_TEXT - self._reply_length
            self._truncated |= len(data["text"]) > available
            text = data["text"][:available]
            if text:
                last = self._reply[-1] if self._reply else None
                if last and last.emotion == self._emotion and last.intensity == self._intensity:
                    last.text += text
                else:
                    self._reply.append(SpokenPassage(text, self._emotion, self._intensity))
                self._reply_length += len(text)
        elif kind == "speech.end" and self._reply:
            self._awaiting_text = False
            self._job = asyncio.create_task(self._speak(self._reply, self._truncated, self._japanese))
            self._reply = []
            self._reply_length = 0
            self._truncated = self._japanese = False

    async def _speak(self, passages, truncated, japanese):
        duration = 0.0
        try:
            backend = audio.synthesis_backend()
            for passage in passages:
                for segment in audio.segments(passage.text, group_sentences=backend != "system", japanese=japanese):
                    wav = await audio.synthesize_segment(segment, japanese=japanese, backend=backend,
                                                         emotion=passage.emotion, intensity=passage.intensity)
                    rate, pcm, envelope = await asyncio.to_thread(audio.playback_data, wav)
                    duration += len(pcm) / (rate * 2)
                    if duration > audio.MAX_PLAYBACK_SECONDS:
                        await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=True)
                        return
                    performance = {"text": segment, "emotion": passage.emotion, "intensity": passage.intensity}
                    await self._send_segment(rate, pcm, envelope, performance)
            await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=truncated)
        except audio.SynthesisError as exc:
            await self._error(str(exc))
        except (OSError, ValueError, wave.Error, EOFError):
            await self._error("語音合成失敗，請確認本機語音引擎與發音檔。")

    async def _send_segment(self, rate, pcm, envelope, performance):
        await self.bus.publish("voice.playback.begin", epoch=self.epoch, rate=rate,
                               length=len(pcm), mouth=envelope, performance=performance)
        for offset in range(0, len(pcm), audio.CHUNK_BYTES):
            chunk = pcm[offset:offset + audio.CHUNK_BYTES]
            self._ack.clear()
            self._expected_ack = offset + len(chunk)
            await self.bus.publish("voice.playback.chunk", epoch=self.epoch, offset=offset,
                                   data=audio.encode_chunk(chunk))
            # Bound the Godot WebSocket queue even at a reduced idle frame rate.
            try:
                await asyncio.wait_for(self._ack.wait(), timeout=10)
            except TimeoutError as exc:
                raise audio.SynthesisError("桌寵音訊接收逾時。") from exc
            finally:
                self._expected_ack = None
        await self.bus.publish("voice.playback.end", epoch=self.epoch)

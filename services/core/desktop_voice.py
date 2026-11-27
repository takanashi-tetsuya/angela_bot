"""Spoken output and optional microphone turns for an authenticated desktop session."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from time import monotonic
import wave

from packages.protocol.contracts.voice import SpeechRequest, VoiceAssetError
from services.core.plugin_manager import load_voice
from services.voice import desktop_audio as audio


MICROPHONE_EVENTS = frozenset({"voice.microphone", "voice.capture.begin", "voice.capture.chunk",
                               "voice.capture.end", "voice.interrupt"})


@dataclass
class SpokenPassage:
    text: str
    emotion: str
    intensity: float
    visual_question: bool = False


class DesktopVoice:
    def __init__(self, bus, submit_text, cancel_turn, *, experimental_microphone=False):
        self.bus, self.submit_text, self.cancel_turn = bus, submit_text, cancel_turn
        self.experimental_microphone = experimental_microphone
        self.enabled = False
        self.epoch = 0
        self._capture = None
        self._job = None
        self._stream = False
        self._voice_turn = False
        self._stream_queue: asyncio.Queue[SpokenPassage | None] | None = None
        self._reply: list[SpokenPassage] = []
        self._reply_length = 0
        self._emotion = "neutral"
        self._intensity = 0.0
        self._awaiting_text = False
        self._truncated = False
        self._ack = asyncio.Event()
        self._expected_ack = None
        self._luna = None
        self._microphone = False
        self._ended_at = None
        self._turn_metrics = {}
        self._last_audio_sent = None
        self._last_audio_played = None
        self._next_segment = 0
        self._pending_playback = {}
        bus.subscribe(self._observe)

    def diagnostics(self):
        """Report the selected output, microphone timings and last PCM delivery."""
        turn = self._turn_metrics.copy()
        if self.capturing:
            turn["audio_received_ms"] = self._capture.received * 1000 // (audio.RATE * 2)
        status = {"experimental_microphone": self.experimental_microphone, "microphone": self._microphone, "turn": turn}
        status.update(self.output_status())
        if self._last_audio_sent:
            status["last_audio_sent"] = self._last_audio_sent.copy()
        if self._last_audio_played:
            status["last_audio_played"] = self._last_audio_played.copy()
        return status

    def output_status(self):
        try:
            backend = audio.synthesis_backend()
            status = {"configured_backend": backend}
            if backend == "stellar":
                status["plugin"] = load_voice().status()
            return status
        except (audio.SynthesisError, OSError, ValueError) as exc:
            return {"configured_backend": None, "error": str(exc)}

    @property
    def capturing(self):
        return self._capture is not None and self._capture.buffer is not None

    def prioritizes_conversation(self):
        return self._microphone and (self.capturing or self._awaiting_text or self._voice_turn
                                     or (self._job is not None and not self._job.done()))

    def _mark(self, stage, metric=None):
        if self._turn_metrics.get("epoch") != self.epoch:
            return
        if metric and self._ended_at is not None:
            if metric in self._turn_metrics:
                return
            self._turn_metrics[metric] = round((monotonic() - self._ended_at) * 1000)
        self._turn_metrics["stage"] = stage

    async def _microphone_state(self, enabled):
        self._microphone = enabled
        if not enabled and self._luna is not None:
            session, self._luna = self._luna, None
            await session.close()
        elif enabled:
            try:
                backend = audio.synthesis_backend()
            except audio.SynthesisError:
                # ASR and text delivery still work. The render path reports the audio error.
                return
            if backend != "qwen-luna":
                return
            if self._luna is None:
                from services.voice.rvc import LunaSession
                self._luna = LunaSession()
            self._luna.warm()

    async def _stop(self):
        job, self._job = self._job, None
        capture, self._capture = self._capture, None
        self._stream_queue = None
        self._pending_playback.clear()
        if job is not None and job is not asyncio.current_task():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        if capture is not None:
            await capture.close()
        self._reply = []
        self._reply_length = 0
        self._awaiting_text = False
        self._truncated = False
        self._expected_ack = None

    async def close(self):
        self.enabled = False
        try:
            await self._stop()
        finally:
            await self._microphone_state(False)

    async def _error(self, message):
        self._mark("error")
        await self.bus.publish("voice.error", epoch=self.epoch, message=message[:256])

    async def handle(self, kind, payload):
        if kind in MICROPHONE_EVENTS and not self.experimental_microphone:
            return
        epoch = payload.get("epoch")
        if kind in {"voice.configure", "voice.capture.begin", "voice.interrupt"}:
            if epoch <= self.epoch:
                return
            if self.capturing:
                self._mark("capture_interrupted")
            self.epoch = epoch
            self.enabled = False
            await self._stop()
            if kind == "voice.configure":
                await self._microphone_state(False)
                if self._voice_turn:
                    await self.cancel_turn()
                self._voice_turn = False
                self.enabled = payload["enabled"]
                self._stream = self.enabled and payload.get("stream", False)
                if self.enabled:
                    status = self.output_status()
                    issue = status.get("error") or status.get("plugin", {}).get("error")
                    if issue:
                        await self._error(f"Angela 聲音插件無法載入。{issue}")
                return
            # Interrupting speech also stops an in-flight model reply before starting the next turn.
            self._voice_turn = False
            await self.cancel_turn()
            self.enabled = True
            if kind == "voice.capture.begin":
                self._ended_at = None
                self._turn_metrics = {"epoch":epoch, "stage":"listening"}
                # Older renderers first report the open mic at speech onset.
                if payload.get("stream", self._stream):
                    await self._microphone_state(True)
                self._stream = payload.get("stream", self._stream)
                from .desktop_microphone import MicrophoneCapture
                async def partial(text):
                    if self.enabled and self.epoch == epoch and self.capturing:
                        await self.bus.publish("voice.transcript.partial", epoch=epoch, text=text)
                self._capture = MicrophoneCapture(payload.get("language", "ja"), self._stream, partial)
            return
        if not self.enabled or epoch != self.epoch:
            return
        if kind == "voice.microphone":
            await self._microphone_state(payload["enabled"])
            return
        if kind == "voice.playback.started":
            segment = payload.get("segment")
            if segment is not None:
                played = self._pending_playback.pop(segment, None)
                if played is None:
                    return
                self._last_audio_played = played
            if "end_to_reply_ms" in self._turn_metrics:
                self._mark("playback_started", "end_to_playback_ms")
            return
        if kind == "voice.playback.ack":
            if payload["offset"] == self._expected_ack:
                self._ack.set()
            return
        if kind == "voice.capture.chunk" and self.capturing:
            try:
                self._capture.append(payload)
            except ValueError:
                await self._stop()
                await self._error("輸入音訊的格式或長度無效。")
        elif kind == "voice.capture.end" and self.capturing:
            self._ended_at = monotonic()
            self._mark("recognizing")
            self._job = asyncio.create_task(self._transcribe(self._capture, self._capture.seal(), epoch))

    async def _transcribe(self, capture, pcm, epoch):
        try:
            text, audible = await capture.recognize(pcm)
        except (OSError, ValueError, TimeoutError):
            if self.epoch != epoch:
                return
            await self._error("語音辨識失敗，請確認本機 whisper-cli 與多語模型。")
            return
        if self.epoch != epoch:
            return
        if not text:
            self._mark("no_speech", "end_to_asr_ms")
            if self._stream:
                if audible:
                    await self.bus.publish("voice.error", epoch=epoch, message="收到聲音，但沒有辨認出文字。麥克風仍在聆聽。")
                await self.bus.publish("voice.playback.done", epoch=epoch, truncated=False)
            else:
                await self._error("未辨識到語音，請再說一次。")
            return
        self._voice_turn = True
        self._mark("thinking", "end_to_asr_ms")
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
        if kind == "error" and self._voice_turn:
            self._mark("chat_error")
        if kind == "avatar.state" and data["state"] == "thinking":
            # A new text turn can arrive while the preceding voice reply is still playing.
            await self._stop()
            self._emotion, self._intensity = "neutral", 0.0
            self._awaiting_text = True
            await self.bus.publish("voice.playback.reset", epoch=self.epoch)
        elif kind == "avatar.state" and data["state"] == "idle" and self._awaiting_text:
            self._awaiting_text = self._voice_turn = False
            # Tool-only and empty turns have no speech.end to release hands-free listening.
            await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=False)
        elif kind == "chat.reply":
            if self._voice_turn:
                self._mark("synthesizing", "end_to_reply_ms")
            available = audio.MAX_TEXT - self._reply_length
            self._truncated |= len(data["text"]) > available
            text = data["text"][:available]
            if text:
                last = self._reply[-1] if self._reply else None
                if last and last.emotion == self._emotion and last.intensity == self._intensity:
                    last.text += text
                else:
                    if self._stream and last:
                        self._enqueue_clauses(final=True)
                    self._reply.append(SpokenPassage(text, self._emotion, self._intensity))
                self._reply_length += len(text)
                if self._stream:
                    self._enqueue_clauses()
        elif kind == "speech.end" and (self._reply or self._stream_queue is not None):
            self._awaiting_text = self._voice_turn = False
            if self._stream:
                self._enqueue_clauses(final=True)
                if self._stream_queue is not None:
                    self._stream_queue.put_nowait(None)
                else:
                    await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=self._truncated)
            else:
                self._job = asyncio.create_task(self._speak(self._reply, self._truncated))
                self._reply = []
                self._reply_length = 0
                self._truncated = False

    def _enqueue_clauses(self, *, final=False):
        if not self._reply:
            return
        passage = self._reply[-1]
        ready, passage.text = audio.ready_clauses(passage.text, final=final)
        if not passage.text:
            self._reply.pop()
        if not ready:
            return
        if self._stream_queue is None:
            # MAX_TEXT bounds the sum of queued and spoken text for this turn.
            self._stream_queue = asyncio.Queue()
            self._job = asyncio.create_task(self._speak_stream(self._stream_queue))
        for clause in ready:
            self._stream_queue.put_nowait(SpokenPassage(clause, passage.emotion, passage.intensity))

    async def _speak_stream(self, queue):
        async def passages():
            while (next_passage := await queue.get()) is not None:
                yield next_passage

        await self._render(passages())

    async def _speak(self, passages, truncated, *, before_playback=None, origin="chat"):
        async def segments():
            backend = audio.synthesis_backend()
            for passage in passages:
                for text in audio.segments(passage.text, group_sentences=backend != "system", japanese=True):
                    yield SpokenPassage(text, passage.emotion, passage.intensity, passage.visual_question)

        return await self._render(segments(), truncated, before_playback=before_playback, origin=origin)

    def available_for_performance(self):
        return (self.enabled and self.epoch > 0 and not self.capturing and not self._awaiting_text
                and not self._voice_turn and (self._job is None or self._job.done()))

    def start_performance(self, passage: SpokenPassage, *, before_playback=None):
        """Share live synthesis, audio ACKs, cancellation and captions with normal replies."""
        if not self.available_for_performance():
            return None
        self._truncated = False
        self._job = asyncio.create_task(self._speak([passage], False, before_playback=before_playback, origin="autonomous"))
        return self._job

    async def _render(self, passages: AsyncIterator[SpokenPassage], truncated=False, *, before_playback=None, origin="chat"):
        duration = 0.0
        try:
            backend = audio.synthesis_backend()
            async for passage in passages:
                wav = None
                details = {"emotion": passage.emotion, "intensity": passage.intensity}
                plugin = None
                if backend == "stellar":
                    plugin = load_voice()
                    details = plugin.performance(SpeechRequest(passage.text, "ja", passage.emotion, passage.intensity))
                if passage.visual_question:
                    from services.voice import question_audio
                    wav = await asyncio.to_thread(question_audio.read, passage.text, backend, passage.emotion, plugin=plugin)
                if wav is None:
                    options = {"luna_session": self._luna} if self._luna is not None and backend == "qwen-luna" else {}
                    if plugin is not None:
                        options["voice_plugin"] = plugin
                    wav = await audio.synthesize_segment(passage.text, japanese=True, backend=backend,
                                                         emotion=passage.emotion, intensity=passage.intensity, **options)
                rate, pcm, envelope = await asyncio.to_thread(audio.playback_data, wav)
                if before_playback is not None and not await before_playback():
                    return False
                duration += len(pcm) / (rate * 2)
                if duration > audio.MAX_PLAYBACK_SECONDS:
                    await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=True)
                    return False
                performance = {"text": passage.text, "emotion": passage.emotion, "intensity": passage.intensity}
                sent = {"backend": backend, "rate_hz": rate, "origin": origin}
                self._next_segment += 1
                segment = self._next_segment
                # Old clients can play audio without sending segment receipts.
                if len(self._pending_playback) >= audio.MAX_TEXT:
                    self._pending_playback.pop(next(iter(self._pending_playback)))
                self._pending_playback[segment] = {**sent, **details}
                await self._send_segment(rate, pcm, envelope, performance, segment)
                self._last_audio_sent = sent
            await self.bus.publish("voice.playback.done", epoch=self.epoch, truncated=truncated or self._truncated)
            return True
        except (audio.SynthesisError, VoiceAssetError) as exc:
            await self._error(str(exc))
        except (OSError, ValueError, wave.Error, EOFError):
            await self._error("語音合成失敗，請確認本機語音引擎與發音檔。")
        return False

    async def _send_segment(self, rate, pcm, envelope, performance, segment):
        await self.bus.publish("voice.playback.begin", epoch=self.epoch, rate=rate,
                               length=len(pcm), mouth=envelope, performance=performance, segment=segment)
        # Four base64-encoded chunks fit within the negotiated Godot input buffer.
        # Wait for the cumulative ACK so each individual chunk need not cost a render frame.
        window = 4 * audio.CHUNK_BYTES
        for start in range(0, len(pcm), window):
            end = min(start + window, len(pcm))
            self._ack.clear()
            self._expected_ack = end
            try:
                for offset in range(start, end, audio.CHUNK_BYTES):
                    chunk = pcm[offset:offset + audio.CHUNK_BYTES]
                    await self.bus.publish("voice.playback.chunk", epoch=self.epoch, offset=offset,
                                           data=audio.encode_chunk(chunk))
                await asyncio.wait_for(self._ack.wait(), timeout=10)
            except TimeoutError as exc:
                raise audio.SynthesisError("桌寵音訊接收逾時。") from exc
            finally:
                self._expected_ack = None
        await self.bus.publish("voice.playback.end", epoch=self.epoch)

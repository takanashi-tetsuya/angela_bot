"""Spoken replies and optional microphone turns for the connected desktop.

Wire protocol (each event carries the client's ``epoch``; stale epochs are ignored):
- client voice.configure{enabled} turns reading aloud on or off.
- server voice.playback.reset when a new reply starts, then per clause
  voice.playback.begin{rate,length,mouth,performance,segment}, voice.playback.chunk{offset,data}
  (the client acks every few chunks with voice.playback.ack{offset}), voice.playback.end,
  and finally voice.playback.done{truncated}, or voice.error{message}.
- With a microphone: client voice.capture.begin{language} / .chunk{offset,data} / .end;
  server voice.transcript.partial{text} while it listens and voice.transcript{text} at the end.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from angela.domain import Voice, VoiceOptions
from angela.voice import Clip, Recognizer, SpeechEngine, SpeechError, prepare_clip, speech_clauses
from angela.voice.engines import MAX_TEXT
from angela.voice.live import CHUNK_BYTES, Utterance

log = logging.getLogger(__name__)

Broadcast = Callable[[str, dict[str, Any]], Awaitable[bool]]
ACK_WINDOW = 4 * CHUNK_BYTES
ACK_SECONDS = 10
MAX_SPOKEN_SECONDS = 120


class DesktopVoice:
    def __init__(self, broadcast: Broadcast, engine: SpeechEngine | None, recognizer: Recognizer | None,
                 submit: Callable[[str], None], interrupt: Callable[[], None]) -> None:
        self.broadcast, self.engine, self.recognizer = broadcast, engine, recognizer
        self.submit, self.interrupt = submit, interrupt
        self.epoch = 0
        self.read_aloud = False
        self.options: VoiceOptions | None = None
        self._job: asyncio.Task | None = None
        self._utterance: Utterance | None = None
        self._ack = asyncio.Event()
        self._expected_ack: int | None = None
        self._segment = 0

    @property
    def active(self) -> bool:
        return self.read_aloud and self.engine is not None

    @property
    def speaking(self) -> bool:
        return self._job is not None and not self._job.done()

    def greeting(self) -> list[tuple[str, dict[str, Any]]]:
        """Events that tell a newly connected client what this server can do."""
        return [("voice.live.supported", {})] if self.recognizer is not None else []

    # ---- client events --------------------------------------------------
    async def handle(self, kind: str, payload: dict[str, Any]) -> bool:
        """Handle a voice.* event; returns False for kinds this class does not know."""
        epoch = payload.get("epoch")
        if type(epoch) is not int:
            return kind.startswith("voice.")
        if kind == "voice.configure":
            if epoch > self.epoch:
                self.epoch = epoch
                await self.stop()
                self.options = None
                self.read_aloud = payload.get("enabled") is True
                log.info("Desktop read-aloud %s", "enabled" if self.read_aloud else "disabled")
                if self.read_aloud:
                    problem = "沒有設定語音引擎（config.toml 的 [voice] engine）。" if self.engine is None \
                        else self.engine.problem()
                    if problem:
                        self.read_aloud = False
                        await self._send("voice.error", message=problem)
                    elif self.engine:
                        self.options = self.engine.options()
                        if self.options:
                            log.info("Available voices: %s", ", ".join(self.options.styles))
        elif kind == "voice.playback.ack":
            if epoch == self.epoch and payload.get("offset") == self._expected_ack:
                self._ack.set()
        elif kind == "voice.interrupt":
            if epoch > self.epoch:
                self.epoch = epoch
                await self.stop()
        elif kind == "voice.capture.begin":
            await self._begin_capture(epoch, payload)
        elif kind == "voice.capture.chunk":
            if epoch == self.epoch and self._utterance is not None:
                try:
                    self._utterance.append(payload.get("offset"), payload.get("data", ""))
                except ValueError:
                    await self._drop_capture()
                    await self._send("voice.error", message="收到的麥克風音訊格式不正確。")
        elif kind == "voice.capture.end":
            if epoch == self.epoch and self._utterance is not None:
                utterance, self._utterance = self._utterance, None
                self._job = asyncio.create_task(self._transcribe(utterance, epoch))
        # voice.playback.started and voice.microphone are receipts the server does not need.
        return kind.startswith("voice.")

    async def _begin_capture(self, epoch: int, payload: dict[str, Any]) -> None:
        if self.recognizer is None or epoch <= self.epoch:
            return
        self.epoch = epoch
        await self.stop()
        self.interrupt()   # talking over Angela stops the reply in progress
        language = payload.get("language") if payload.get("language") in ("auto", "ja", "zh", "en") else "auto"

        async def caption(text: str) -> None:
            if self.epoch == epoch:
                await self._send("voice.transcript.partial", text=text)

        self._utterance = Utterance(self.recognizer, language, caption)

    async def _transcribe(self, utterance: Utterance, epoch: int) -> None:
        try:
            text, audible = await utterance.finish()
        except (OSError, TimeoutError, ValueError) as exc:
            log.warning("speech recognition failed: %s", exc)
            if self.epoch == epoch:
                await self._send("voice.error", message="語音辨識失敗，請確認 whisper-cli 與模型。")
            return
        finally:
            await utterance.close()
        if self.epoch != epoch:
            return
        if not text:
            if audible:
                await self._send("voice.error", message="有聽到聲音，但沒有辨識出文字。")
            await self._send("voice.playback.done", truncated=False)
            return
        await self._send("voice.transcript", text=text)
        self.submit(text)

    # ---- replies ------------------------------------------------------------
    async def begin_reply(self) -> None:
        """A new reply is being prepared: stop speaking and let the client show it is thinking."""
        if self.active:
            await self.stop()
            await self._send("voice.playback.reset")

    async def speak(self, text: str, emotion: str, voice: Voice | None = None) -> None:
        if not self.active:
            return
        await self.stop()
        await self._send("voice.playback.reset")
        selection = voice or Voice.for_emotion(emotion)
        self._job = asyncio.create_task(self._render(text[:MAX_TEXT], emotion, selection, len(text) > MAX_TEXT))

    async def finish_reply(self) -> None:
        """A turn ended without speech (an error, for example): release the client's wait."""
        if self.active and not self.speaking:
            await self._send("voice.playback.done", truncated=False)

    async def _render(self, text: str, emotion: str, voice: Voice, truncated: bool) -> None:
        assert self.engine is not None
        intensity = Voice.for_emotion(emotion).intensity
        clauses = speech_clauses(text)
        pending: asyncio.Task | None = None
        seconds = 0.0
        try:
            if clauses:
                log.info("Synthesizing %d clause(s) with %s (voice=%s, intensity=%.2f, face=%s)",
                         len(clauses), self.engine.name, voice.style, voice.intensity, emotion)
                pending = asyncio.create_task(self.engine.synthesize(clauses[0], voice.style, voice.intensity))
            for index, clause in enumerate(clauses):
                wav = await pending
                # Synthesize the next clause while this one is being delivered.
                pending = (asyncio.create_task(self.engine.synthesize(clauses[index + 1], voice.style, voice.intensity))
                           if index + 1 < len(clauses) else None)
                clip = await asyncio.to_thread(prepare_clip, wav)
                seconds += clip.seconds
                if seconds > MAX_SPOKEN_SECONDS:
                    truncated = True
                    break
                await self._deliver(clip, {"text": clause, "emotion": emotion, "intensity": intensity})
            await self._send("voice.playback.done", truncated=truncated)
        except asyncio.CancelledError:
            raise
        except (SpeechError, OSError, ValueError, TimeoutError) as exc:
            log.warning("speech synthesis failed: %s", exc)
            message = str(exc) if isinstance(exc, SpeechError) else "語音合成失敗，請確認本機語音引擎。"
            await self._send("voice.error", message=message[:256])
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def _deliver(self, clip: Clip, performance: dict[str, Any]) -> None:
        self._segment += 1
        await self._send("voice.playback.begin", rate=clip.rate, length=len(clip.pcm), mouth=clip.mouth,
                         performance=performance, segment=self._segment)
        for start in range(0, len(clip.pcm), ACK_WINDOW):
            end = min(start + ACK_WINDOW, len(clip.pcm))
            self._ack.clear()
            self._expected_ack = end
            try:
                for offset in range(start, end, CHUNK_BYTES):
                    data = base64.b64encode(clip.pcm[offset:offset + CHUNK_BYTES]).decode("ascii")
                    await self._send("voice.playback.chunk", offset=offset, data=data)
                await asyncio.wait_for(self._ack.wait(), ACK_SECONDS)
            except TimeoutError as exc:
                raise SpeechError("桌面沒有及時接收音訊。") from exc
            finally:
                self._expected_ack = None
        await self._send("voice.playback.end")

    # ---- housekeeping -------------------------------------------------------
    async def _send(self, kind: str, **payload: Any) -> None:
        await self.broadcast(kind, {"epoch": self.epoch, **payload})

    async def _drop_capture(self) -> None:
        utterance, self._utterance = self._utterance, None
        if utterance is not None:
            await utterance.close()

    async def stop(self) -> None:
        job, self._job = self._job, None
        if job is not None and job is not asyncio.current_task() and not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        await self._drop_capture()

    async def close(self) -> None:
        self.read_aloud = False
        self.epoch = 0
        self.options = None
        await self.stop()

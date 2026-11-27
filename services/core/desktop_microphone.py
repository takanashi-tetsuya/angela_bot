"""One optional desktop microphone utterance, including incremental recognition."""

import base64
import binascii

import numpy as np

from services.voice import desktop_audio as audio
from services.voice.live_transcription import LiveTranscription


class MicrophoneCapture:
    MAX_LIVE_BYTES = audio.RATE * 2 * 300

    def __init__(self, language, stream, on_partial):
        self.language = language
        self.buffer = bytearray()
        # LiveTranscription consumes committed windows from buffer. Offsets and
        # the five-minute limit cover the entire utterance including those windows.
        self.received = 0
        self.live = LiveTranscription(language, on_partial) if stream else None
        self.limit = self.MAX_LIVE_BYTES if stream else audio.MAX_RECORDING

    def append(self, payload):
        try:
            chunk = base64.b64decode(payload["data"], validate=True)
        except binascii.Error as exc:
            raise ValueError("Invalid PCM encoding") from exc
        if (not chunk or len(chunk) % 2 or len(chunk) > audio.CHUNK_BYTES
                or payload["offset"] != self.received or self.received + len(chunk) > self.limit):
            raise ValueError("Invalid PCM chunk or offset")
        self.buffer.extend(chunk)
        self.received += len(chunk)
        if self.live is not None:
            self.live.feed(self.buffer)

    def seal(self):
        pcm = self.buffer
        self.buffer = None
        return bytes(pcm)

    async def recognize(self, pcm):
        if self.live is None:
            text = await audio.recognize(pcm, language=self.language)
        else:
            text = await self.live.finish(pcm)
        if text or len(pcm) < audio.RATE * 2 // 5:
            return text, False
        samples = np.frombuffer(pcm, dtype="<i2")
        return text, samples.max() > 64 or samples.min() < -64

    async def close(self):
        self.buffer = None
        if self.live is not None:
            await self.live.close()

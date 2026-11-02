"""Live calls: the call audio streams in while it happens and is processed once when it ends.

During a call, audio arrives in small pieces (16 kHz mono, 16-bit PCM) and is only held in
memory. Nothing is transcribed, detected, sent, audited or receipted while the call is live.
When the call ends, the whole recording goes through the normal pipeline once (transcription,
detection, router, receipt, bleeping). If the call is abandoned, the audio is dropped.
"""

from __future__ import annotations

import io
import wave

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16-bit mono


class LiveLimitError(Exception):
    """The live call exceeded the configured audio length."""


class LiveCall:
    def __init__(self, max_seconds: float) -> None:
        self._max_bytes = int(max_seconds * BYTES_PER_SECOND)
        self._audio = bytearray()  # the whole call, in memory only

    @property
    def seconds(self) -> float:
        return round(len(self._audio) / BYTES_PER_SECOND, 2)

    def add_audio(self, data: bytes) -> None:
        if len(self._audio) + len(data) > self._max_bytes:
            raise LiveLimitError(f"The call exceeds the {self._max_bytes // BYTES_PER_SECOND} s limit.")
        self._audio.extend(data[: len(data) // 2 * 2])

    def wav_bytes(self) -> bytes:
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(bytes(self._audio))
        return out.getvalue()

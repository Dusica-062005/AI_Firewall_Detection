"""Live calls over /api/live, with a transcriber stub (no model download)."""

from __future__ import annotations

import json

import numpy as np
import pytest
from starlette.websockets import WebSocketDisconnect

from app.audio.live import LiveCall, LiveLimitError
from app.audio.transcriber import Transcript, join_words

RATE = 16000


def tone(seconds: float = 1.0) -> bytes:
    """Non-silent synthetic audio (a 220 Hz tone), 16 kHz mono 16-bit PCM."""
    t = np.arange(int(seconds * RATE)) / RATE
    return (6000 * np.sin(2 * np.pi * 220 * t)).astype("<i2").tobytes()


def transcript(text: str) -> Transcript:
    joined, words = join_words([(w, i * 0.3, i * 0.3 + 0.25) for i, w in enumerate(text.split())])
    return Transcript(text=joined, language="en", duration_s=1.0, model="stub", transcription_ms=5.0, words=words)


class TranscriberStub:
    """Transcribes the whole call once; counts calls so tests can prove nothing ran live."""

    status = "READY"
    message = "stub"

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def transcribe(self, path, language=None) -> Transcript:
        self.calls += 1
        return transcript(self.text)


@pytest.fixture
def live_harness(harness_factory, tmp_path):
    def factory(text: str, **overrides):
        h = harness_factory(audio_temp_dir=tmp_path / "live-tmp", **overrides)
        h.container.transcriber = TranscriberStub(text)
        return h

    return factory


def run_call(h, seconds: int, start: dict | None = None):
    """Stream ``seconds`` of audio, stop, and return every message received."""
    messages = []
    with h.client.websocket_connect("/api/live") as ws:
        ws.send_json({"type": "start", "profile": "standard", "channel": "voice", "mode": "full", **(start or {})})
        messages.append(ws.receive_json())
        for _ in range(seconds):
            ws.send_bytes(tone(1.0))
        ws.send_json({"type": "stop"})
        while True:
            try:
                message = ws.receive_json()
            except WebSocketDisconnect:
                break
            messages.append(message)
            if message["type"] in ("result", "error"):
                break
    return messages


def test_the_call_is_processed_once_when_it_ends(live_harness):
    h = live_harness("Hello, my name is John Smith. I need my appointment moved to Monday.")
    messages = run_call(h, 2)
    assert messages[0] == {"type": "ready", "max_seconds": h.container.settings.max_audio_seconds}
    result = messages[-1]["result"]
    assert messages[-1]["type"] == "result" and result["decision"] == "REDACTED"
    assert "John Smith" not in result["redacted_transcript"]
    assert result["transcription"]["format"] == "wav" and result["transcription"]["duration_s"] == 1.0
    assert h.container.transcriber.calls == 1
    receipts = h.container.receipts.all()
    assert len(receipts) == 1 and json.loads(receipts[0].body)["audio"]["format"] == "wav"
    assert len(h.receiver_transport.handoff_requests()) == 1


def test_no_transcription_or_captions_during_the_call(live_harness):
    h = live_harness("Hello, my name is John Smith.")
    with h.client.websocket_connect("/api/live") as ws:
        ws.send_json({"type": "start", "profile": "standard"})
        ws.receive_json()
        for second in (1, 2):
            ws.send_bytes(tone(1.0))
            assert ws.receive_json() == {"type": "status", "seconds": float(second)}
        assert h.container.transcriber.calls == 0
        assert h.receiver_transport.requests == [] and h.container.receipts.all() == []
    # Disconnecting without "stop": nothing is transcribed, processed, recorded or sent.
    assert h.container.transcriber.calls == 0
    assert h.receiver_transport.requests == [] and h.container.receipts.all() == []


def test_progress_shows_the_protected_transcript_before_the_model_calls(live_harness):
    h = live_harness("Hello, my name is John Smith. I need my appointment moved to Monday.")
    messages = run_call(h, 2)
    progress = [m for m in messages if m["type"] == "progress"]
    assert [m["stage"] for m in progress] == ["transcribing", "protecting", "protected", "local_ai", "cloud"]
    preview = progress[2]
    assert "[PERSON_1]" in preview["redacted_transcript"] and "John Smith" not in json.dumps(progress)
    assert preview["redacted_transcript"] == messages[-1]["result"]["redacted_transcript"]
    assert messages.index(progress[-1]) < len(messages) - 1  # all progress comes before the result


def test_inspect_mode_reports_no_model_stages(live_harness):
    h = live_harness("Hello, my name is John Smith.")
    messages = run_call(h, 1, start={"mode": "inspect"})
    assert [m["stage"] for m in messages if m["type"] == "progress"] == ["transcribing", "protecting", "protected"]
    assert messages[-1]["type"] == "result"


def test_a_call_without_audio_is_not_processed(live_harness):
    h = live_harness("Hello.")
    messages = run_call(h, 0)
    assert messages[-1]["code"] == "AUDIO_EMPTY"
    assert h.container.transcriber.calls == 0 and h.container.receipts.all() == []


def test_a_call_without_speech_is_not_processed(live_harness):
    h = live_harness("")
    messages = run_call(h, 2)
    assert messages[-1]["type"] == "error" and messages[-1]["code"] == "EMPTY_TRANSCRIPT"
    assert h.container.receipts.all() == [] and h.receiver_transport.requests == []


def test_the_temp_file_is_deleted_after_the_call(live_harness, tmp_path):
    h = live_harness("Hello, my name is John Smith.")
    run_call(h, 1)
    assert list((tmp_path / "live-tmp").iterdir()) == []


def test_too_long_call_is_stopped_without_processing(live_harness):
    h = live_harness("Hello.", max_audio_seconds=5)
    messages = run_call(h, 6)
    assert messages[-1]["code"] == "AUDIO_TOO_LONG"
    assert h.container.transcriber.calls == 0
    assert h.container.receipts.all() == [] and h.receiver_transport.requests == []


def test_unknown_profile_and_bad_start_are_rejected(live_harness):
    h = live_harness("")
    messages = run_call(h, 0, start={"profile": "nope"})
    assert messages[-1]["code"] == "UNKNOWN_PROFILE"
    with h.client.websocket_connect("/api/live") as ws:
        ws.send_json({"type": "hello"})
        assert ws.receive_json()["code"] == "INVALID_START"


def test_other_origins_are_refused(live_harness):
    h = live_harness("")
    with pytest.raises(WebSocketDisconnect):
        with h.client.websocket_connect("/api/live", headers={"origin": "http://evil.example"}) as ws:
            ws.receive_json()


def test_bleeped_audio_is_returned_when_requested(live_harness):
    h = live_harness("Hello, my name is John Smith.")
    messages = run_call(h, 2, start={"bleep": True})
    assert messages[-1]["result"]["bleep"]["audio_base64"]


def test_live_call_buffer_limits_and_wav():
    call = LiveCall(max_seconds=2)
    call.add_audio(tone(1.5) + b"\x01")  # an odd trailing byte is dropped
    assert call.seconds == 1.5
    assert call.wav_bytes()[:4] == b"RIFF"
    with pytest.raises(LiveLimitError):
        call.add_audio(tone(1.0))

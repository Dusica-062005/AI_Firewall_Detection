"""Live calls over a WebSocket: /api/live.

Protocol (JSON text frames, plus binary audio frames):

    client -> {"type": "start", "profile": "standard", "channel": "voice", "mode": "full", "bleep": true}
    server -> {"type": "ready", "max_seconds": 300}
    client -> binary frames: 16 kHz mono 16-bit little-endian PCM, any size
    server -> {"type": "status", "seconds": 12.0}            (about once per second of audio)
    client -> {"type": "stop"}
    server -> {"type": "progress", "stage": "transcribing" | "protecting" | "protected" | "local_ai" | "cloud"}
              ("protected" also carries "decision" and the final "redacted_transcript")
    server -> {"type": "result", "result": <AudioProcessResult>}   (the normal pipeline, once)
    server -> {"type": "error", "code": "...", "message": "..."}   (then the socket closes)

There is no live transcription: during the call the audio is only held in memory. Only after
"stop" is it transcribed and run through the router, receipts and (if allowed) the cloud
handoff. If the client disconnects before "stop", nothing is processed and the audio is dropped.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from app.api.errors import ApiError
from app.api.routes.audio import finish_audio_call
from app.audio.live import LiveCall, LiveLimitError
from app.audio.transcriber import TranscriptionError
from app.container import Container
from app.schemas.requests import ProcessingMode

logger = logging.getLogger(__name__)
router = APIRouter(tags=["live"])

PROFILE_MAX = 40
CHANNELS = {"voice", "chat", "email", "sms"}


async def _error(ws: WebSocket, code: str, message: str) -> None:
    await ws.send_json({"type": "error", "code": code, "message": message})
    await ws.close()


@router.websocket("/live")
async def live(ws: WebSocket) -> None:
    container: Container = ws.app.state.container
    settings = container.settings
    origin = ws.headers.get("origin")
    if origin and origin not in settings.cors_origin_list:
        await ws.close(code=1008)  # browsers do not apply CORS to WebSockets, so check the origin here
        return
    await ws.accept()

    try:
        start = await ws.receive_json()
    except (WebSocketDisconnect, ValueError, KeyError):
        return
    profile = str(start.get("profile", "standard"))[:PROFILE_MAX]
    channel = str(start.get("channel", "voice"))
    try:
        mode = ProcessingMode(start.get("mode", "full"))
    except ValueError:
        await _error(ws, "INVALID_MODE", "mode must be inspect, local or full.")
        return
    bleep = bool(start.get("bleep", False))
    if start.get("type") != "start" or channel not in CHANNELS:
        await _error(ws, "INVALID_START", "Send {\"type\": \"start\"} with a valid profile and channel first.")
        return
    if container.policy_status["status"] != "READY":
        await _error(ws, "POLICY_UNAVAILABLE", "Policy configuration is not loaded; processing is disabled.")
        return
    if profile not in {p.id for p, _ in container.policy_service.profiles()}:
        await _error(ws, "UNKNOWN_PROFILE", f"Unknown policy profile '{profile}'.")
        return

    call = LiveCall(settings.max_audio_seconds)
    await ws.send_json({"type": "ready", "max_seconds": settings.max_audio_seconds})

    reported = 0
    try:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return  # nothing is processed; the audio is dropped with the call
            if message.get("bytes") is not None:
                call.add_audio(message["bytes"])
                if int(call.seconds) > reported:
                    reported = int(call.seconds)
                    await ws.send_json({"type": "status", "seconds": call.seconds})
            elif message.get("text") is not None and '"stop"' in message["text"]:
                break
    except LiveLimitError as exc:
        await _error(ws, "AUDIO_TOO_LONG", f"{exc} Nothing was processed.")
        return
    except WebSocketDisconnect:
        return

    if call.seconds < 0.5:
        await _error(ws, "AUDIO_EMPTY", "No audio was received. Nothing was processed.")
        return
    await _finish(ws, container, call, profile, channel, mode, bleep)


async def _finish(ws, container, call, profile, channel, mode, bleep) -> None:
    """The only pass: transcribe the whole call, then the normal pipeline.

    Each stage is reported as it starts: the model calls take most of the time on a CPU, and the
    protected transcript is ready long before they finish.
    """

    async def progress(stage: str, details: dict) -> None:
        await ws.send_json({"type": "progress", "stage": stage, **details})

    wav = call.wav_bytes()
    try:
        await progress("transcribing", {})
    except Exception:  # noqa: BLE001 - the call was ended with "stop", so it is processed regardless
        pass
    temp_dir = container.settings.audio_temp_dir
    if temp_dir is not None:
        temp_dir.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(suffix=".wav", dir=temp_dir)
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(wav)
        try:
            transcript = await run_in_threadpool(container.transcriber.transcribe, path)
        except TranscriptionError as exc:
            await _error(ws, exc.code, f"{exc.message} Nothing was processed.")
            return
        except Exception:  # noqa: BLE001 - nothing is processed or sent
            await _error(ws, "TRANSCRIPTION_FAILED", "The call could not be transcribed. Nothing was processed.")
            return
    finally:
        path.unlink(missing_ok=True)
    if not transcript.text.strip():
        await _error(ws, "EMPTY_TRANSCRIPT", "No speech was recognized in the call. Nothing was processed.")
        return
    try:
        result = await finish_audio_call(
            container, transcript, "wav", profile, channel, mode, wav if bleep else None, progress=progress,
        )
    except ApiError as exc:
        await _error(ws, exc.code, exc.message)
        return
    await ws.send_json({"type": "result", "result": result.model_dump(mode="json")})
    await ws.close()

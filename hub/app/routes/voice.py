"""The `voice` service: local speech-to-text (whisper.cpp, kept warm on its own port per instance) and text-to-speech.
Rolled out blue/green like jobs: the new instance warms its own whisper-server before it takes requests."""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..voice import VoiceError, VoiceFilter
from .common import SpeakIn, auth

router = APIRouter()


def _name(s) -> str:
    return getattr(getattr(s, "chat", None), "name", None) or os.environ.get("DEVTOLI_ASSISTANT_NAME") or "Dev"


@router.get("/api/voice/status", dependencies=auth)
async def voice_status(request: Request):
    return {**request.app.state.voice.status(), "assistant_name": _name(request.app.state)}


@router.post("/api/voice/warm", dependencies=auth)
async def voice_warm(request: Request):
    stt = request.app.state.voice.stt
    return {"ready": bool(stt and stt.available() and await stt.warm())}


@router.post("/api/voice/transcribe", dependencies=auth)
async def voice_transcribe(request: Request, require_name: int = 0):
    """Transcribe, then say whether it is worth sending to the assistant (fillers, Whisper hallucinations and learned
    `ignore:` rules are not; with require_name=1 only utterances addressed to the assistant by name are)."""
    s = request.app.state
    stt = s.voice.stt
    if not stt or not stt.available():
        raise HTTPException(503, "no local speech-to-text: run scripts/setup-voice.sh (whisper.cpp + model)")
    audio = await request.body()
    if len(audio) < 100:
        raise HTTPException(400, "no audio")
    s.inflight += 1
    try:
        out = await stt.transcribe(audio, request.headers.get("content-type", "audio/webm"))
    except VoiceError as e:
        raise HTTPException(502, str(e))
    finally:
        s.inflight -= 1
    vf = VoiceFilter(getattr(s, "memory", None), _name(s))
    send, reason, text = vf.check(out["text"], require_name=bool(require_name))
    return {"text": out["text"] if not send else text, "ms": out["ms"], "send": send, "reason": reason}


@router.post("/api/voice/speak", dependencies=auth)
async def voice_speak(body: SpeakIn, request: Request):
    s = request.app.state
    tts = s.voice.tts
    if not tts or not tts.available():
        raise HTTPException(503, "no local text-to-speech (macOS `say` not found)")
    if not body.text.strip():
        raise HTTPException(400, "nothing to say")
    s.inflight += 1
    try:
        audio = await tts.speak(body.text)
    except VoiceError as e:
        raise HTTPException(502, str(e))
    finally:
        s.inflight -= 1
    return Response(content=audio, media_type=tts.media_type, headers={"Cache-Control": "no-store"})

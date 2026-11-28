"""Local voice for the cockpit: whisper.cpp for speech-to-text, macOS `say` for text-to-speech.

One STT and one TTS interface so a better local voice (Kokoro) or a cloud provider can plug in behind the same
environment variables without touching routes or the page. Everything runs as argv subprocesses on temp files.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Mapping

import httpx
from .paths import home

MODELS_DIR = home() / "models"
SPEAK_LIMIT = 4000


class VoiceError(RuntimeError):
    pass


async def _run(args: list[str], timeout: float, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as e:
        raise VoiceError(f"could not start {args[0]}: {e}") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise VoiceError(f"{Path(args[0]).name} timed out after {timeout}s")
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


# ---------- text clean-up for speech ----------
_FENCE = re.compile(r"```.*?```", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\((?:https?:)?[^)]*\)")
_URL = re.compile(r"https?://\S+")
_INLINE = re.compile(r"`([^`]*)`")
_EMPH = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_HEAD = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.M)
_BULLET = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?", re.M)
_TABLE = re.compile(r"^\s*\|.*\|\s*$", re.M)


def strip_markdown(text: str) -> str:
    """Turn a markdown reply into words a voice can read: no fences, links become their text, URLs become 'a link'."""
    t = _FENCE.sub("", text or "")
    t = _LINK.sub(r"\1", t)
    t = _URL.sub("a link", t)
    t = _INLINE.sub(r"\1", t)
    t = _EMPH.sub(r"\2", t)
    t = _HEAD.sub("", t)
    t = _BULLET.sub("", t)
    t = _TABLE.sub("", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ---------- speech to text ----------
class WhisperSTT:
    """whisper.cpp. With `server_bin`, a `whisper-server` child keeps the model loaded (≈2 s per utterance on an M1
    instead of ≈14 s cold); without it, or if it fails to start, each call runs `whisper-cli`."""
    provider = "whisper.cpp"

    def __init__(self, bin: str, model: str, ffmpeg: str = "ffmpeg", language: str = "en", threads: int = 4,
                 server_bin: str | None = None, port: int = 8178) -> None:
        self.bin, self.model, self.ffmpeg, self.language, self.threads = bin, model, ffmpeg, language, int(threads)
        self.server_bin, self.port = server_bin, int(port)
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    def available(self) -> bool:
        return (bool(shutil.which(self.bin)) or bool(self.server_bin and shutil.which(self.server_bin))) \
            and Path(self.model).is_file() and bool(shutil.which(self.ffmpeg))

    def server_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def _url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def warm(self) -> bool:
        """Start whisper-server (once) and wait until it answers. False when there is no server binary or it failed."""
        if self.server_running():
            return True
        if not self.server_bin or not shutil.which(self.server_bin) or not Path(self.model).is_file():
            return False
        async with self._lock:
            if self.server_running():
                return True
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    self.server_bin, "-m", self.model, "--host", "127.0.0.1", "--port", str(self.port), "-t", str(self.threads), "-l", self.language,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            except OSError:
                self._proc = None
                return False
            async with httpx.AsyncClient(timeout=2) as client:
                for _ in range(120):  # up to a minute: the turbo model takes a few seconds to load
                    if self._proc.returncode is not None:
                        self._proc = None
                        return False
                    with contextlib.suppress(httpx.HTTPError):
                        if (await client.get(self._url + "/")).status_code < 500:
                            return True
                    await asyncio.sleep(0.5)
            await self.close()
            return False

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, 15)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, 9)

    async def _via_server(self, wav: Path) -> str | None:
        if not await self.warm():
            return None
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.post(self._url + "/inference", files={"file": ("in16k.wav", wav.read_bytes(), "audio/wav")},
                                      data={"response_format": "json", "temperature": "0.0"})
            if r.status_code != 200:
                return None
            return str(r.json().get("text", ""))
        except (httpx.HTTPError, ValueError):
            return None

    async def transcribe(self, audio: bytes, mime: str = "audio/webm") -> dict:
        if not audio or len(audio) < 100:
            raise VoiceError("no audio")
        ext = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3"}
        suffix = ext.get((mime or "").split(";")[0].strip().lower(), ".bin")
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="devtoli-voice-") as d:
            src, wav = Path(d) / f"in{suffix}", Path(d) / "in16k.wav"
            src.write_bytes(audio)
            code, _, err = await _run([self.ffmpeg, "-y", "-loglevel", "error", "-i", str(src), "-ar", "16000", "-ac", "1", "-f", "wav", str(wav)], timeout=30)
            if code != 0 or not wav.exists():
                raise VoiceError(f"could not decode the audio: {err.strip()[:200] or 'ffmpeg failed'}")
            out = await self._via_server(wav)
            if out is None:
                code, out, err = await _run([self.bin, "-m", self.model, "-f", str(wav), "-nt", "-np", "-l", self.language, "-t", str(self.threads)], timeout=120)
                if code != 0:
                    raise VoiceError(f"whisper failed: {err.strip()[-300:] or code}")
        lines = [l.strip() for l in out.splitlines() if l.strip() and not l.strip().startswith("[")]  # drop [BLANK_AUDIO] etc.
        text = re.sub(r"\s+", " ", " ".join(lines)).strip()
        return {"text": text, "ms": int((time.monotonic() - t0) * 1000)}


# ---------- text to speech ----------
class SayTTS:
    provider = "say"
    media_type = "audio/wav"

    def __init__(self, voice: str = "Samantha", rate: int | None = None, say_bin: str | None = None) -> None:
        self.voice, self.rate = voice, rate
        self.say_bin = say_bin or "say"
        self._explicit = say_bin is not None

    def available(self) -> bool:
        if not shutil.which(self.say_bin):
            return False
        return self._explicit or platform.system() == "Darwin"

    async def speak(self, text: str) -> bytes:
        words = strip_markdown(text)
        if not words:
            raise VoiceError("nothing to say")
        if len(words) > SPEAK_LIMIT:
            words = words[:SPEAK_LIMIT] + "…"
        with tempfile.TemporaryDirectory(prefix="devtoli-voice-") as d:
            txt, wav = Path(d) / "say.txt", Path(d) / "say.wav"
            txt.write_text(words)
            args = [self.say_bin, "-v", self.voice, "--file-format=WAVE", "--data-format=LEI16@22050", "-o", str(wav), "-f", str(txt)]
            if self.rate:
                args += ["-r", str(self.rate)]
            code, _, err = await _run(args, timeout=60)
            if code != 0 or not wav.exists():
                raise VoiceError(f"say failed: {err.strip()[-200:] or code}")
            return wav.read_bytes()


# ---------- wiring ----------
class Voice:
    def __init__(self, stt: WhisperSTT | None, tts: SayTTS | None) -> None:
        self.stt, self.tts = stt, tts

    async def close(self) -> None:
        if self.stt and hasattr(self.stt, "close"):
            await self.stt.close()

    def status(self) -> dict:
        return {
            "stt": {"provider": self.stt.provider if self.stt else None, "model": Path(self.stt.model).name if self.stt else None,
                    "available": bool(self.stt and self.stt.available())},
            "tts": {"provider": self.tts.provider if self.tts else None, "voice": self.tts.voice if self.tts else None,
                    "available": bool(self.tts and self.tts.available())},
        }


def _default_model(models_dir: Path) -> str | None:
    if not models_dir.is_dir():
        return None
    preferred = models_dir / "ggml-large-v3-turbo.bin"
    if preferred.is_file():
        return str(preferred)
    candidates = sorted(models_dir.glob("ggml-*.bin"), key=lambda p: p.stat().st_size, reverse=True)
    return str(candidates[0]) if candidates else None


def build_voice(env: Mapping[str, str] | None = None, models_dir: Path | None = None) -> Voice:
    env = os.environ if env is None else env
    models_dir = Path(env.get("DEVTOLI_MODELS_DIR") or models_dir or MODELS_DIR).expanduser()
    stt: WhisperSTT | None = None
    if env.get("DEVTOLI_STT", "whisper") != "none":
        bin = env.get("DEVTOLI_WHISPER_BIN") or shutil.which("whisper-cli") or shutil.which("whisper-cpp") or "whisper-cli"
        model = env.get("DEVTOLI_WHISPER_MODEL") or _default_model(models_dir) or str(models_dir / "ggml-large-v3-turbo.bin")
        server = env.get("DEVTOLI_WHISPER_SERVER") or shutil.which("whisper-server")
        stt = WhisperSTT(bin=bin, model=model, ffmpeg=env.get("DEVTOLI_FFMPEG_BIN") or "ffmpeg",
                         language=env.get("DEVTOLI_WHISPER_LANG") or "en", threads=int(env.get("DEVTOLI_WHISPER_THREADS") or 4),
                         server_bin=server if server and server != "none" else None, port=int(env.get("DEVTOLI_WHISPER_PORT") or 8178))
    tts: SayTTS | None = None
    if env.get("DEVTOLI_TTS", "say") != "none":
        rate = env.get("DEVTOLI_SAY_RATE")
        tts = SayTTS(voice=env.get("DEVTOLI_SAY_VOICE") or "Samantha", rate=int(rate) if rate else None, say_bin=env.get("DEVTOLI_SAY_BIN") or None)
    return Voice(stt, tts)


# ---------- what is worth sending to the assistant ----------
FILLERS = {
    "thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching", "thanks for listening",
    "okay", "ok", "alright", "all right", "hmm", "hm", "uh", "um", "yes", "no", "yeah", "yep", "nope", "bye", "goodbye", "you",
    "the end", "silence", "blank audio", "please subscribe", "like and subscribe", "see you next time", "so", "and", "oh",
}
HALLUCINATION_HINTS = ("subtitles by", "amara.org", "copyright", "transcribed by", "www.", "http")
SHORT_COMMANDS = {"stop", "status", "inbox", "pause", "continue", "cancel", "repeat", "help", "undo", "merge", "approve", "report"}


class VoiceFilter:
    """Decides whether a transcript is something the operator meant to say to the assistant.
    Built-in rules catch Whisper's silence hallucinations ("Thank you.") and fillers; `ignore: <phrase>` notes in the
    `voice` memory scope add rules the operator or the assistant learned; `require_name` makes hands-free listening
    only react when addressed by name ("Dev, …"), stripping the name from what is sent."""

    def __init__(self, memory=None, assistant_name: str = "Dev") -> None:
        self.memory = memory
        self.name = (assistant_name or "Dev").strip()

    @staticmethod
    def _norm(text: str) -> str:
        t = re.sub(r"\[.*?\]", " ", (text or "").lower())
        t = re.sub(r"[^a-z0-9' ]+", " ", t)
        return re.sub(r"\s+", " ", t).strip()

    def rules(self) -> list[str]:
        out = []
        if self.memory is not None:
            try:
                for e in self.memory.all("voice"):
                    t = e.get("text", "")
                    if t.lower().startswith("ignore:"):
                        out.append(self._norm(t.split(":", 1)[1]))
            except Exception as e:  # noqa: BLE001 - a broken memory file must not stop listening, but it must be seen
                print(f"voice: ignore rules unavailable: {type(e).__name__}: {e}", flush=True)
        return [r for r in out if r]

    def check(self, text: str, require_name: bool = False) -> tuple[bool, str | None, str]:
        raw = (text or "").strip()
        norm = self._norm(raw)
        if not norm:
            return False, "empty", raw
        if norm in FILLERS or norm.rstrip("s") in FILLERS:
            return False, "filler", raw
        if any(h in norm for h in HALLUCINATION_HINTS):
            return False, "hallucination", raw
        words = norm.split()
        if len(set(words)) == 1 and len(words) >= 3:
            return False, "repetition", raw
        for rule in self.rules():
            if rule and rule in norm:
                return False, "memory rule", raw
        if len(words) < 2 and norm not in SHORT_COMMANDS:
            return False, "too short", raw
        if require_name:
            m = re.match(rf"^\s*(?:hey|hi|hello|ok|okay)?[\s,]*{re.escape(self.name.lower())}\b[\s,.:!?-]*", raw, flags=re.I)
            if not m:
                return False, "not addressed", raw
            raw = raw[m.end():].strip() or raw
            if not self._norm(raw):
                return False, "empty", raw
        return True, None, raw

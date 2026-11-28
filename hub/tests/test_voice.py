import json
import stat

import pytest

from app.voice import SayTTS, VoiceError, WhisperSTT, build_voice, strip_markdown

FAKE_WHISPER = '''#!/usr/bin/env python3
import json, os, sys, pathlib
d = pathlib.Path(__file__).parent
(d / "whisper-args.json").write_text(json.dumps(sys.argv[1:]))
wav = sys.argv[sys.argv.index("-f") + 1]
assert wav.endswith(".wav") and os.path.getsize(wav) > 0, wav
if os.environ.get("FAKE_WHISPER_FAIL"):
    print("ggml error: model broken", file=sys.stderr); sys.exit(3)
print(os.environ.get("FAKE_WHISPER_TEXT", " Hello from whisper.\\n"))
'''
FAKE_FFMPEG = '''#!/usr/bin/env python3
import sys, shutil, os
args = sys.argv[1:]
src = args[args.index("-i") + 1]; dst = args[-1]
if os.path.getsize(src) == 0:
    print("Invalid data found when processing input", file=sys.stderr); sys.exit(1)
shutil.copyfile(src, dst)
'''
FAKE_SAY = '''#!/usr/bin/env python3
import json, sys, pathlib, struct
d = pathlib.Path(__file__).parent
args = sys.argv[1:]
(d / "say-args.json").write_text(json.dumps(args))
text = pathlib.Path(args[args.index("-f") + 1]).read_text()
(d / "say-text.txt").write_text(text)
out = pathlib.Path(args[args.index("-o") + 1])
pcm = b"\\x00\\x00" * 2205
out.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 22050, 44100, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm)
'''


def _script(path, body):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    b = tmp_path / "bin"
    b.mkdir()
    monkeypatch.delenv("FAKE_WHISPER_FAIL", raising=False)
    monkeypatch.delenv("FAKE_WHISPER_TEXT", raising=False)
    model = tmp_path / "ggml-large-v3-turbo.bin"
    model.write_bytes(b"model")
    return {"whisper": _script(b / "whisper-cli", FAKE_WHISPER), "ffmpeg": _script(b / "ffmpeg", FAKE_FFMPEG), "say": _script(b / "say", FAKE_SAY), "model": model, "bin": b}


async def test_transcribe_runs_ffmpeg_then_whisper(fakes):
    stt = WhisperSTT(bin=str(fakes["whisper"]), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"]), language="en", threads=4)
    assert stt.available() is True
    out = await stt.transcribe(b"x" * 500, "audio/webm;codecs=opus")
    assert out["text"] == "Hello from whisper." and isinstance(out["ms"], int)
    args = json.loads((fakes["bin"] / "whisper-args.json").read_text())
    assert args[args.index("-m") + 1] == str(fakes["model"]) and args[args.index("-f") + 1].endswith(".wav")
    assert "-nt" in args and "-np" in args and args[args.index("-l") + 1] == "en" and args[args.index("-t") + 1] == "4"


async def test_transcribe_rejects_empty_and_blank(fakes, monkeypatch):
    stt = WhisperSTT(bin=str(fakes["whisper"]), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"]))
    with pytest.raises(VoiceError, match="no audio"):
        await stt.transcribe(b"", "audio/webm")
    monkeypatch.setenv("FAKE_WHISPER_TEXT", "[BLANK_AUDIO]")
    assert (await stt.transcribe(b"x" * 500, "audio/webm"))["text"] == ""


async def test_transcribe_reports_whisper_failure(fakes, monkeypatch):
    monkeypatch.setenv("FAKE_WHISPER_FAIL", "1")
    stt = WhisperSTT(bin=str(fakes["whisper"]), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"]))
    with pytest.raises(VoiceError, match="model broken"):
        await stt.transcribe(b"x" * 500, "audio/webm")


def test_unavailable_when_model_or_binary_missing(fakes, tmp_path):
    assert WhisperSTT(bin=str(fakes["whisper"]), model=str(tmp_path / "nope.bin"), ffmpeg=str(fakes["ffmpeg"])).available() is False
    assert WhisperSTT(bin=str(tmp_path / "nope"), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"])).available() is False


def test_strip_markdown():
    src = "# Title\n\n- Run `pytest` and see [docs](https://x.y). **Done**.\n```bash\npytest -q\n```\nMore at https://example.com/path now."
    assert strip_markdown(src) == "Title\n\nRun pytest and see docs. Done.\n\nMore at a link now."


async def test_say_speaks_plain_words_and_returns_wav(fakes):
    tts = SayTTS(voice="Samantha", say_bin=str(fakes["say"]))
    assert tts.available() is True
    wav = await tts.speak("# Title\n\nRun `pytest`. **Done**.")
    assert wav.startswith(b"RIFF") and b"WAVE" in wav[:16]
    args = json.loads((fakes["bin"] / "say-args.json").read_text())
    assert args[args.index("-v") + 1] == "Samantha" and "--file-format=WAVE" in args and args[args.index("-o") + 1].endswith(".wav")
    assert (fakes["bin"] / "say-text.txt").read_text() == "Title\n\nRun pytest. Done."


async def test_say_truncates_long_text_and_rejects_empty(fakes):
    tts = SayTTS(say_bin=str(fakes["say"]))
    await tts.speak("word " * 2000)
    spoken = (fakes["bin"] / "say-text.txt").read_text()
    assert len(spoken) <= 4001 and spoken.endswith("…")
    with pytest.raises(VoiceError):
        await tts.speak("   ")


def test_build_voice_from_env(fakes, tmp_path):
    env = {"DEVTOLI_WHISPER_BIN": str(fakes["whisper"]), "DEVTOLI_WHISPER_MODEL": str(fakes["model"]), "DEVTOLI_SAY_BIN": str(fakes["say"]), "DEVTOLI_FFMPEG_BIN": str(fakes["ffmpeg"]), "DEVTOLI_SAY_VOICE": "Karen"}
    v = build_voice(env)
    s = v.status()
    assert s["stt"] == {"provider": "whisper.cpp", "model": "ggml-large-v3-turbo.bin", "available": True}
    assert s["tts"] == {"provider": "say", "voice": "Karen", "available": True}
    off = build_voice({**env, "DEVTOLI_STT": "none", "DEVTOLI_TTS": "none"})
    assert off.stt is None and off.tts is None and off.status()["stt"]["available"] is False
    missing = build_voice({**env, "DEVTOLI_WHISPER_MODEL": str(tmp_path / "gone.bin")})
    assert missing.status()["stt"]["available"] is False


def test_build_voice_picks_largest_model_in_models_dir(fakes, tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / "ggml-base.en.bin").write_bytes(b"small")
    (models / "ggml-large-v3-turbo.bin").write_bytes(b"much bigger model file")
    v = build_voice({"DEVTOLI_WHISPER_BIN": str(fakes["whisper"]), "DEVTOLI_FFMPEG_BIN": str(fakes["ffmpeg"]), "DEVTOLI_SAY_BIN": str(fakes["say"])}, models_dir=models)
    assert v.status()["stt"]["model"] == "ggml-large-v3-turbo.bin"
    v2 = build_voice({"DEVTOLI_WHISPER_BIN": str(fakes["whisper"]), "DEVTOLI_FFMPEG_BIN": str(fakes["ffmpeg"]), "DEVTOLI_SAY_BIN": str(fakes["say"])}, models_dir=tmp_path / "empty")
    assert v2.status()["stt"]["available"] is False


FAKE_SERVER = '''#!/usr/bin/env python3
import json, sys, pathlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
args = sys.argv[1:]
port = int(args[args.index("--port") + 1])
pathlib.Path(__file__).parent.joinpath("server-args.json").write_text(json.dumps(args))
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(n)
        pathlib.Path(__file__).parent.joinpath("server-hits.txt").open("a").write(f"{self.path} {len(body)}\\n")
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"text": " Hello from server.\\n"}).encode())
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


@pytest.fixture
def fake_server(fakes):
    return _script(fakes["bin"] / "whisper-server", FAKE_SERVER)


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_server_mode_starts_once_and_posts_wav(fakes, fake_server):
    stt = WhisperSTT(bin=str(fakes["whisper"]), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"]), server_bin=str(fake_server), port=free_port())
    try:
        assert stt.server_running() is False
        assert await stt.warm() is True and stt.server_running() is True
        out = await stt.transcribe(b"x" * 500, "audio/webm")
        assert out["text"] == "Hello from server."
        await stt.transcribe(b"y" * 500, "audio/webm")
        hits = (fakes["bin"] / "server-hits.txt").read_text().splitlines()
        assert len(hits) == 2 and all(h.startswith("/inference ") for h in hits)
        args = json.loads((fakes["bin"] / "server-args.json").read_text())
        assert args[args.index("-m") + 1] == str(fakes["model"]) and args[args.index("--port") + 1] == str(stt.port) and args[args.index("--host") + 1] == "127.0.0.1"
        assert not (fakes["bin"] / "whisper-args.json").exists()  # the CLI was never used
    finally:
        await stt.close()
    assert stt.server_running() is False


async def test_server_mode_falls_back_to_cli_when_server_missing(fakes, tmp_path):
    stt = WhisperSTT(bin=str(fakes["whisper"]), model=str(fakes["model"]), ffmpeg=str(fakes["ffmpeg"]), server_bin=str(tmp_path / "no-server"), port=free_port())
    assert await stt.warm() is False
    assert (await stt.transcribe(b"x" * 500, "audio/webm"))["text"] == "Hello from whisper."
    await stt.close()


def test_voice_filter_drops_fillers_hallucinations_and_memory_rules(tmp_path):
    from app.memory import FileMemory
    from app.voice import VoiceFilter
    mem = FileMemory(tmp_path / "memory")
    vf = VoiceFilter(mem, assistant_name="Dev")
    for junk in ("Thank you.", "thanks for watching!", "Okay.", "hmm", "you", "[BLANK_AUDIO]", "Subtitles by the Amara.org community", "yeah yeah yeah yeah", "   "):
        send, reason, _ = vf.check(junk)
        assert send is False, junk
    assert vf.check("stop")[0] is True  # a one-word command still goes through
    assert vf.check("what is waiting on me?")[0] is True
    mem.add("voice", "ignore: over and out")
    send, reason, _ = vf.check("Over and out.")
    assert send is False and reason == "memory rule"
    # wake word: only when asked for; the name is stripped from what is sent
    send, reason, text = vf.check("Dev, what is waiting on me?", require_name=True)
    assert send is True and text == "what is waiting on me?"
    send, reason, _ = vf.check("what is waiting on me?", require_name=True)
    assert send is False and reason == "not addressed"
    assert vf.check("Hey Dev what's up", require_name=True)[2] == "what's up"

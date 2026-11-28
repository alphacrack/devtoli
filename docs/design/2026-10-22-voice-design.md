# Talk to the cockpit — design

Date: 2026-10-22. Status: approved in chat ("Local only"); implemented under the assumptions in §6.

## 1. Intent

**You asked for:** a talk-to-AI feature: keep talking and hearing while you work, using the best speech-to-text and text-to-speech available. You chose **local only**: no cloud speech keys, nothing leaves the machine.

**What that means here.** A voice loop on the cockpit's Assistant: you speak, the hub transcribes locally, the existing `claude -p` assistant answers (and can now operate the cockpit), the hub speaks the answer with a local voice. Hands-free mode keeps listening, cuts the reply when you start talking, and announces cockpit events (run finished, spec ready, CI failed) so you can work away from the screen.

**Success:** with the hub running natively on your Mac, press the mic (or hold Space), say "what is waiting on me", hear the answer within a few seconds of finishing the sentence, then say "launch an agent on my-app to add a dry-run flag" and see the run appear, all without touching the keyboard.

## 2. What "best local" means on a Mac

- **STT: whisper.cpp with `large-v3-turbo`** (OpenAI's best open Whisper, 4 decoder layers, 99 languages, 1.6 GB), Metal-accelerated on Apple Silicon through Homebrew's `whisper-cpp`. No Python packages involved. `base.en` (148 MB) is downloaded too as a fast fallback.
- **TTS: macOS `say`**: zero install, ~1–2 s to synthesise a sentence to WAV, voice selectable (`Samantha` default; "Enhanced"/"Premium" voices downloadable in System Settings → Accessibility → Spoken Content → System Voice → Manage Voices, then `DEVTOLI_SAY_VOICE="Ava (Premium)"`).
- **Seam for better voices later:** `voice.py` has one STT and one TTS interface; a Kokoro (MLX) voice or a cloud provider plugs in behind env variables without touching routes or UI.
- **Browser fallback:** when the hub has no STT (whisper not installed) or no TTS (not macOS), the page uses the browser's `SpeechRecognition` / `speechSynthesis`, so Talk works, just worse.

## 3. Architecture

```
mic ─► browser VAD (AudioWorklet-free: AnalyserNode RMS) ─► MediaRecorder webm/opus
    ─► POST /api/voice/transcribe ─► ffmpeg → 16 kHz mono wav ─► whisper-cli ─► text
    ─► POST /api/chat (claude -p, gh + devtolictl) ─► reply text
    ─► POST /api/voice/speak ─► say → wav ─► <audio> playback (barge-in pauses it)
```

### 3.1 `hub/app/voice.py`
- `WhisperSTT(bin, model, ffmpeg="ffmpeg", language="en", threads=4)`: `available()`; `async transcribe(audio: bytes, mime: str) -> {"text", "ms"}`. Writes the blob to a temp file, converts with `ffmpeg -i in -ar 16000 -ac 1 -f wav out.wav`, runs `whisper-cli -m MODEL -f out.wav -nt -np -l LANG -t THREADS`, returns stdout trimmed. Errors → `VoiceError` with the stderr tail.
- `SayTTS(voice="Samantha", rate=None)`: `available()` (Darwin + `say` on PATH); `async speak(text) -> bytes` (WAV, `say -v VOICE --file-format=WAVE --data-format=LEI16@22050 -o out.wav -f text.txt`). Text over 4,000 chars is cut with "…". Markdown is stripped before speaking (code fences removed, inline code kept as words, links reduced to their text).
- `build_voice(env) -> (stt | None, tts | None)` from `DEVTOLI_STT` (`whisper`|`none`, default auto), `DEVTOLI_WHISPER_BIN` (auto: `whisper-cli`, then `whisper-cpp`), `DEVTOLI_WHISPER_MODEL` (default `~/devtoli/models/ggml-large-v3-turbo.bin`, else the largest `ggml-*.bin` there), `DEVTOLI_WHISPER_LANG`, `DEVTOLI_TTS` (`say`|`none`, default auto), `DEVTOLI_SAY_VOICE`, `DEVTOLI_SAY_RATE`.
- `status()` → `{"stt": {"provider","model","available"}, "tts": {"provider","voice","available"}}`.

### 3.2 Routes (`main.py`, all behind the token)
| Route | Does |
|---|---|
| `GET /api/voice/status` | the status dict above (the page decides between hub voice and browser fallback) |
| `POST /api/voice/transcribe` (multipart `audio`) | `{text, ms}`; 503 when no STT; 400 on empty audio |
| `POST /api/voice/speak` `{text}` | `audio/wav` bytes; 503 when no TTS |

### 3.3 The assistant can operate the cockpit
- `scripts/devtolictl` (Python, stdlib only) wraps the hub API: `status`, `repos`, `inbox`, `runs [--repo R]`, `run ID`, `launch REPO --prompt P [--mode worktree|local] [--model M] [--budget USD]`, `message ID TEXT`, `stop ID`, `onboard REPO`, `delegate REPO --title T --story S [--criteria C …] [--route github|local]`, `issue REPO N`, `approve|reject|spec|retry REPO N [--reason]`. Reads `DEVTOLI_URL` (default `http://127.0.0.1:8080`) and `DEVTOLI_TOKEN`. Prints compact text a model can read.
- `claude_cli.py`: `--allowedTools "Bash(gh *)" "Bash(devtolictl *)"`, `scripts/` prepended to the child's PATH, and the system prompt gains a short section: what `devtolictl` does, and the rule that it launches runs or creates issues only when the user asked for that in this conversation.

### 3.4 UI (`static/voice.js` + Assistant panel)
- Controls in the Assistant header: **🎙 Talk** (click to toggle, or hold **Space** anywhere outside an input), **Hands-free** toggle, **Announce** toggle, a state chip: `off · listening · hearing you · thinking · speaking`.
- Hands-free: mic stays open; VAD = RMS over a 50 ms window against an adaptive noise floor; speech start → `MediaRecorder.start()`, 700 ms of silence after ≥400 ms of speech → stop → transcribe → send to chat → speak reply. If the user speaks while the reply plays, playback pauses (barge-in) and the new utterance is recorded.
- Push-to-talk: record while the button/Space is held.
- Each utterance and reply is also added to the chat log as text; transcripts under 2 characters are dropped; a tiny “heard: …” line shows what was transcribed before sending.
- Announce: `toast()` speaks its text when on (run done/failed, spec created, PR opened); inbox changes between polls are announced as "N things need you".
- Fallbacks: no hub STT → `webkitSpeechRecognition` (Chrome-based browsers); no hub TTS → `speechSynthesis`.
- Mic permission is requested on the first Talk; denial shows a one-line note.

### 3.5 Setup
`scripts/setup-voice.sh`: `brew install whisper-cpp`, download `ggml-large-v3-turbo.bin` and `ggml-base.en.bin` to `~/devtoli/models`, run a self-test (say a sentence → wav → whisper → compare), print how to add an Enhanced voice. README section "Talk to it".

## 4. Errors
- No mic / permission denied → chip shows "mic blocked", text chat still works.
- whisper fails or times out (30 s) → the chip shows "could not transcribe", audio is dropped, listening resumes.
- Empty/short transcript → ignored silently.
- `say` fails → the reply is still shown as text; fallback to `speechSynthesis` if available.

## 5. Testing
- `test_voice.py`: fake `whisper-cli` and `say` scripts on PATH shims and a fake `ffmpeg`: transcribe returns the fake's text and passes `-m MODEL -f *.wav`; speak returns bytes starting with `RIFF`; markdown stripping; `build_voice` honours env and returns `None` providers when binaries are missing; `status()` shape.
- `test_api.py`: status route; transcribe multipart → text; 503 without STT; speak → `audio/wav`.
- `test_ctl.py`: `devtolictl` argument parsing → `(method, path, body)` for each subcommand via an injected `call`.
- `test_hub.py`: chat argv includes `Bash(devtolictl *)` and PATH contains `scripts`.
- Browser verification on the live hub: speak a question, see transcript + reply + hear it; hands-free barge-in; announce on a demo run.

## 6. Decisions taken
1. whisper.cpp binary over Python Whisper/MLX: no Python-version risk, Metal acceleration, one `brew install`.
2. `say` as the default voice, Kokoro left as a seam: `say` is instant and zero-install; Kokoro needs a Python ≤3.13 environment that this machine does not have.
3. STT/TTS over plain HTTP (one request per utterance) rather than WebSocket streaming: utterances are short, whisper on M1 transcribes a 10 s clip in ~1–2 s, and the reply takes longer to think than to transcribe. Streaming can come later behind the same routes.
4. The assistant gets `devtolictl` rather than raw `curl`: a fixed, documented command surface the model can read, and the deny list stays intact.

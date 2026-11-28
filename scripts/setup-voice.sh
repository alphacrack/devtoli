#!/usr/bin/env bash
# Local voice for the cockpit (nothing leaves your machine, no keys):
#   speech-to-text  whisper.cpp (Homebrew, Metal-accelerated) + OpenAI Whisper large-v3-turbo (1.6 GB) and base.en (148 MB)
#   text-to-speech  macOS `say` (built in; add an Enhanced/Premium voice in System Settings for better quality)
#
#   scripts/setup-voice.sh            install + download + self-test
#   scripts/setup-voice.sh --test     self-test only (say a sentence, transcribe it back)
# Models go to $DEVTOLI_MODELS_DIR (default ~/devtoli/models). The hub picks the largest ggml-*.bin there, or
# DEVTOLI_WHISPER_MODEL. Change the voice with DEVTOLI_SAY_VOICE (see `say -v '?'`).
set -euo pipefail
# ~/devtoli, or ~/.devtoli when ~/devtoli is the source checkout, or an existing ~/devhub from before the rename
# (the same rule as home() in hub/app/paths.py)
DEVTOLI_HOME="${DEVTOLI_HOME:-$(d="$HOME/devtoli"; [ -f "$d/hub/app/paths.py" ] && d="$HOME/.devtoli"; [ -d "$HOME/devhub" ] && [ ! -e "$d" ] && echo "$HOME/devhub" || echo "$d")}"
MODELS="${DEVTOLI_MODELS_DIR:-${DEVHUB_MODELS_DIR:-$DEVTOLI_HOME/models}}"
HF="https://huggingface.co/ggerganov/whisper.cpp/resolve/main"

if [[ "${1:-}" != "--test" ]]; then
  [[ "$(uname)" == "Darwin" ]] || { echo "this script targets macOS (whisper.cpp via Homebrew + say). On Linux: install whisper.cpp yourself and set DEVTOLI_WHISPER_BIN/DEVTOLI_WHISPER_SERVER; TTS needs DEVTOLI_TTS=none (browser voice)." >&2; exit 1; }
  command -v brew >/dev/null || { echo "install Homebrew first: https://brew.sh" >&2; exit 1; }
  command -v ffmpeg >/dev/null || brew install ffmpeg
  command -v whisper-cli >/dev/null || brew install whisper-cpp
  mkdir -p "$MODELS"
  for m in ggml-base.en.bin ggml-large-v3-turbo.bin; do
    if [[ -s "$MODELS/$m" ]]; then echo "model  $m present"; continue; fi
    echo "model  downloading $m …"
    curl -sSL --fail -o "$MODELS/$m.part" "$HF/$m" && mv "$MODELS/$m.part" "$MODELS/$m"
    echo "model  $m $(du -h "$MODELS/$m" | cut -f1)"
  done
fi

echo "== self-test (say → whisper)"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
voice="${DEVTOLI_SAY_VOICE:-Samantha}"
say -v "$voice" --file-format=WAVE --data-format=LEI16@16000 -o "$tmp/t.wav" "Launch an agent on the trader and tell me what is waiting on me."
model="${DEVTOLI_WHISPER_MODEL:-$MODELS/ggml-large-v3-turbo.bin}"
[[ -s "$model" ]] || model="$MODELS/ggml-base.en.bin"
start=$(date +%s)
text="$(whisper-cli -m "$model" -f "$tmp/t.wav" -nt -np -l en 2>/dev/null | tr -s ' \n' ' ' | sed -E 's/^ +| +$//g')"
echo "model  $(basename "$model")  ($(( $(date +%s) - start ))s cold, includes model load; the hub keeps it loaded)"
echo "heard  $text"
if grep -qi "waiting on me" <<<"$text"; then echo "ok     voice loop works"; else echo "warn   transcription looks off; try DEVTOLI_WHISPER_MODEL=$MODELS/ggml-base.en.bin" >&2; fi
say -v '?' | grep -qiE "enhanced|premium" || cat <<EOT

Better voice: System Settings → Accessibility → Spoken Content → System Voice → Manage Voices… → download an
"Enhanced" or "Premium" English voice (e.g. Samantha Enhanced, Ava Premium), then set DEVTOLI_SAY_VOICE="Ava (Premium)".
EOT
echo "Then open the cockpit, click 🎙 Talk (or hold Space), and speak."

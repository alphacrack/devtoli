// Talk to the cockpit: mic → voice activity detection → MediaRecorder → /api/voice/transcribe (whisper.cpp)
// → the assistant (claude -p) → /api/voice/speak (macOS say) → playback. Falls back to the browser's own
// SpeechRecognition / speechSynthesis when the hub has no local STT / TTS.
import { api, token, setToastHook, toast } from "./api.js";

const $ = (id) => document.getElementById(id);
const headers = () => (token ? { "X-Devtoli-Token": token } : {});

export function createVoice({ sendChat, addMsg }) {
  const state = { enabled: false, handsFree: false, announce: false, requireName: false, status: "off", stt: null, tts: null, busy: false, name: "Dev" };
  const SILENCE_MS = 1500, MIN_SPEECH_MS = 600;  // listen patiently: a pause ends a sentence only after a real pause
  let stream = null, ctx = null, analyser = null, recorder = null, chunks = [], raf = 0;
  let speaking = false, speechStart = 0, lastVoice = 0, noise = 0.01, loudSince = 0, holding = false;
  let audioEl = null, recognition = null, mime = "audio/webm";
  try { state.handsFree = localStorage.getItem("voice.handsFree") === "1"; state.announce = localStorage.getItem("voice.announce") === "1"; state.requireName = localStorage.getItem("voice.requireName") === "1"; } catch {}

  function set(status) {
    state.status = status;
    const el = $("v-state");
    if (!el) return;
    el.textContent = status;
    el.className = `pill ${status === "listening" ? "good" : status === "hearing you" ? "run" : status === "thinking" ? "warn" : status === "speaking" ? "run" : status === "off" ? "" : "bad"}`;
    $("v-talk")?.classList.toggle("on", state.enabled);
  }

  async function refreshStatus() {
    try {
      const s = await api("/api/voice/status");
      state.stt = s.stt.available ? s.stt : null;
      state.tts = s.tts.available ? s.tts : null;
      state.name = s.assistant_name || "Dev";
      const rn = $("v-requirename"); if (rn) rn.parentElement.lastChild.textContent = ` say "${state.name}" first`;
      const bits = [state.stt ? `ears: ${state.stt.provider} ${state.stt.model}` : "ears: browser", state.tts ? `voice: ${state.tts.provider} ${state.tts.voice}` : "voice: browser"];
      $("v-talk").title = bits.join(" · ") + " · click to toggle listening; hold Space to talk";
      return s;
    } catch { return null; }
  }

  // ---------- mic + VAD ----------
  async function enable() {
    if (state.enabled) return true;
    await refreshStatus();
    if (!state.stt && !("webkitSpeechRecognition" in window || "SpeechRecognition" in window)) {
      toast("No speech-to-text: run scripts/setup-voice.sh (whisper.cpp), or use a Chrome-based browser", true);
      return false;
    }
    if (state.stt) {
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      } catch (e) {
        set("mic blocked");
        toast("Microphone access was denied; allow it for localhost and try again", true);
        return false;
      }
      ctx = new (window.AudioContext || window.webkitAudioContext)();
      const source = ctx.createMediaStreamSource(stream);
      analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      source.connect(analyser);
      mime = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"].find((m) => window.MediaRecorder?.isTypeSupported(m)) || "";
      api("/api/voice/warm", { method: "POST" }).catch(() => {});
      state.enabled = true;
      set("listening");
      loop();
    } else {
      state.enabled = true;
      set("listening");
      if (state.handsFree) startRecognition(true);
    }
    return true;
  }

  function disable() {
    cancelAnimationFrame(raf);
    if (recorder && recorder.state !== "inactive") { try { recorder.stop(); } catch {} }
    recorder = null; chunks = [];
    stream?.getTracks().forEach((t) => t.stop()); stream = null;
    ctx?.close(); ctx = null; analyser = null;
    stopRecognition();
    stopPlayback();
    state.enabled = false; speaking = false;
    set("off");
  }

  function rms() {
    const buf = new Float32Array(analyser.fftSize);
    analyser.getFloatTimeDomainData(buf);
    let s = 0;
    for (const v of buf) s += v * v;
    return Math.sqrt(s / buf.length);
  }

  function loop() {
    if (!state.enabled || !analyser) return;
    const level = rms(), now = performance.now();
    const playing = audioEl && !audioEl.paused && !audioEl.ended;
    if (!speaking && !playing) noise = noise * 0.97 + level * 0.03;  // adaptive noise floor
    const threshold = Math.max(0.012, noise * 3);
    const meter = $("v-meter");
    if (meter) meter.style.setProperty("--lvl", Math.min(1, level / Math.max(threshold * 2, 0.05)).toFixed(2));
    if (state.handsFree && !holding && !state.busy) {
      if (playing) {
        // Barge-in: the mic also hears the reply, so only a loud, sustained signal counts as the user talking.
        if (level > Math.max(0.09, noise * 8)) { if (!loudSince) loudSince = now; else if (now - loudSince > 300) { stopPlayback(); beginSpeech(now); } }
        else loudSince = 0;
      } else if (level > threshold) {
        lastVoice = now;
        if (!speaking) beginSpeech(now);
      } else if (speaking && now - lastVoice > SILENCE_MS) {
        speaking = false;
        if (now - speechStart > MIN_SPEECH_MS) stopRecording(); else cancelRecording();
      }
    }
    raf = requestAnimationFrame(loop);
  }

  function beginSpeech(now) { speaking = true; speechStart = now; lastVoice = now; loudSince = 0; startRecording(); }

  function startRecording() {
    if (!stream || (recorder && recorder.state === "recording")) return;
    chunks = [];
    recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    recorder.onstop = () => { const blob = new Blob(chunks, { type: recorder.mimeType || mime }); chunks = []; if (blob.size > 1000) transcribeBlob(blob); else set("listening"); };
    recorder.start(250);
    set("hearing you");
  }
  function stopRecording() { if (recorder && recorder.state === "recording") recorder.stop(); }
  function cancelRecording() { if (recorder && recorder.state === "recording") { recorder.onstop = null; recorder.stop(); } set("listening"); }

  // ---------- browser fallback STT ----------
  function startRecognition(continuous) {
    const R = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!R || recognition) return;
    recognition = new R();
    recognition.lang = "en-US"; recognition.continuous = continuous; recognition.interimResults = false;
    recognition.onresult = (e) => { const t = Array.from(e.results).slice(e.resultIndex).map((r) => r[0].transcript).join(" ").trim(); if (t) handleTranscript(t); };
    recognition.onerror = (e) => { if (e.error !== "no-speech") toast(`speech recognition: ${e.error}`, true); };
    recognition.onend = () => { recognition = null; if (state.enabled && state.handsFree && !state.busy) startRecognition(true); };
    try { recognition.start(); set("hearing you"); } catch { recognition = null; }
  }
  function stopRecognition() { if (recognition) { recognition.onend = null; try { recognition.stop(); } catch {} recognition = null; } }

  // ---------- transcribe → chat → speak ----------
  // "say Dev first" works like a conversation: once you have addressed the assistant (or it has just answered), follow-up
  // sentences within FOLLOW_UP_MS need no name; the name is only required to start a new exchange.
  const FOLLOW_UP_MS = 120000;
  let lastExchange = 0;
  async function transcribeBlob(blob) {
    state.busy = true;
    set("thinking");
    let out = {};
    try {
      const wake = state.requireName && state.handsFree && !holding && Date.now() - lastExchange > FOLLOW_UP_MS ? "?require_name=1" : "";
      const post = () => fetch("/api/voice/transcribe" + wake, { method: "POST", body: blob, headers: { "Content-Type": blob.type || "audio/webm", ...headers() } });
      let r;
      try { r = await post(); } catch (e) { if (!(e instanceof TypeError)) throw e; }
      if (!r || r.status === 502 || r.status === 503) { await new Promise((res) => setTimeout(res, 1500)); r = await post(); }  // a gateway rollout gap: one more try
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
      out = await r.json();
    } catch (e) {
      toast(`could not transcribe: ${e.message}`, true);
      state.busy = false; set(state.enabled ? "listening" : "off");
      return;
    }
    state.busy = false;
    if (out.send === false) {  // the hub decided this was not meant for the assistant (filler, hallucination, a learned rule, not addressed)
      if (out.text && out.reason !== "empty") addMsg("sys", out.reason === "not addressed" ? `heard: ${out.text}  (ignored: not addressed; "say ${state.name} first" is on, so start with "${state.name}", or untick it)` : `heard: ${out.text}  (ignored: ${out.reason})`);
      set(state.enabled ? "listening" : "off");
      return;
    }
    await handleTranscript((out.text || "").trim());
  }

  // Send, then listen again at once; the reply is spoken when it arrives (queued if you are talking).
  const toSay = [];
  let saying = false;
  async function speakWhenFree(text) {
    toSay.push(text);
    if (saying) return;
    saying = true;
    while (toSay.length) {
      while (state.status === "hearing you" || state.busy) await new Promise((r) => setTimeout(r, 300));
      await speak(toSay.shift());
      set(state.enabled ? "listening" : "off");
    }
    saying = false;
  }
  async function handleTranscript(text) {
    if (text.length < 2) { set(state.enabled ? "listening" : "off"); return; }
    addMsg("sys", `heard: ${text}`);
    lastExchange = Date.now();
    state.busy = false;
    set(state.enabled ? "listening" : "off");
    if (state.enabled && !state.stt && state.handsFree) startRecognition(true);
    try {
      await sendChat(`(voice) ${text}`);  // the reply is spoken by the feed handler (sayAssistant) when it lands
    } catch (e) { toast(e.message, true); }
  }
  function sayAssistant(text) { lastExchange = Date.now(); if (state.enabled) speakWhenFree(text); }

  async function speak(text) {
    if (!text) return;
    set("speaking");
    if (state.tts) {
      try {
        const r = await fetch("/api/voice/speak", { method: "POST", headers: { "Content-Type": "application/json", ...headers() }, body: JSON.stringify({ text }) });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        await play(await r.blob());
        return;
      } catch (e) { /* fall through to the browser voice */ }
    }
    await new Promise((res) => {
      if (!("speechSynthesis" in window)) return res();
      const u = new SpeechSynthesisUtterance(text.replace(/[*_`#>]/g, ""));
      u.onend = u.onerror = () => res();
      speechSynthesis.speak(u);
    });
  }
  function play(blob) {
    return new Promise((res) => {
      stopPlayback();
      audioEl = new Audio(URL.createObjectURL(blob));
      const done = () => { URL.revokeObjectURL(audioEl?.src || ""); res(); };
      audioEl.onended = done; audioEl.onpause = done; audioEl.onerror = done;
      audioEl.play().catch(done);
    });
  }
  function stopPlayback() { if (audioEl) { try { audioEl.pause(); } catch {} audioEl = null; } if ("speechSynthesis" in window) speechSynthesis.cancel(); }

  // ---------- announcements ----------
  function announce(text) { if (state.announce && state.enabled && !state.busy && state.status !== "hearing you") speak(text); }
  setToastHook((text, bad) => announce(text));

  // ---------- controls ----------
  function wire() {
    const talk = $("v-talk"), hf = $("v-handsfree"), an = $("v-announce"), rn = $("v-requirename");
    if (!talk) return;
    hf.checked = state.handsFree; an.checked = state.announce; if (rn) rn.checked = state.requireName;
    rn?.addEventListener("change", () => { state.requireName = rn.checked; try { localStorage.setItem("voice.requireName", rn.checked ? "1" : "0"); } catch {} });
    hf.addEventListener("change", () => { state.handsFree = hf.checked; try { localStorage.setItem("voice.handsFree", hf.checked ? "1" : "0"); } catch {} if (state.enabled && !state.stt) { stopRecognition(); if (hf.checked) startRecognition(true); } });
    an.addEventListener("change", () => { state.announce = an.checked; try { localStorage.setItem("voice.announce", an.checked ? "1" : "0"); } catch {} if (an.checked) speak("Announcements on."); });
    let pressTimer = 0, wasEnabled = false;
    const hold = async () => { holding = true; wasEnabled = state.enabled; if (!(await enable())) { holding = false; return; } if (state.stt) startRecording(); else startRecognition(false); };
    const release = () => { if (!holding) return; holding = false; if (state.stt) { if (recorder?.state === "recording") stopRecording(); } else stopRecognition(); };
    talk.addEventListener("mousedown", (e) => { e.preventDefault(); pressTimer = setTimeout(hold, 180); });
    talk.addEventListener("mouseup", () => { clearTimeout(pressTimer); if (holding) release(); else (state.enabled ? disable() : enable()); });
    talk.addEventListener("mouseleave", () => { clearTimeout(pressTimer); if (holding) release(); });
    document.addEventListener("keydown", (e) => {
      if (e.code !== "Space" || e.repeat || e.metaKey || e.ctrlKey || e.altKey) return;
      if (/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName) || document.querySelector("dialog[open]")) return;
      e.preventDefault(); hold();
    });
    document.addEventListener("keyup", (e) => { if (e.code === "Space" && holding) { e.preventDefault(); release(); } });
    refreshStatus();
  }

  // Test hook: speak `text` with the hub voice, transcribe it back, send it to the assistant, speak the reply.
  async function simulate(text) {
    const r = await fetch("/api/voice/speak", { method: "POST", headers: { "Content-Type": "application/json", ...headers() }, body: JSON.stringify({ text }) });
    const blob = await r.blob();
    await transcribeBlob(new Blob([blob], { type: "audio/wav" }));
  }

  return { enable, disable, speak, announce, sayAssistant, simulate, state, wire, refreshStatus };
}

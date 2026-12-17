// Small helpers shared by the cockpit: authenticated fetch, SSE, formatting, a minimal markdown renderer.
// The token (DEVTOLI_TOKEN) is remembered per browser once given as ?token=, so a new tab needs no URL.
const urlToken = new URLSearchParams(location.search).get("token");
if (urlToken) { try { localStorage.setItem("devtoliToken", urlToken); } catch {} history.replaceState(null, "", "/"); }
export let token = null;
try { token = localStorage.getItem("devtoliToken") || sessionStorage.getItem("devtoliToken") || localStorage.getItem("devhubToken"); } catch {}  // the last key: saved before the rename

export async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(token ? { "X-Devtoli-Token": token } : {}) };
  const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), opts.timeout || 20000);  // a hung request never leaves a dialog stuck
  let r;
  try { r = await fetch(path, { ...opts, signal: ctl.signal, headers: { ...headers, ...(opts.headers || {}) } }); }
  catch (e) { throw e.name === "AbortError" ? Object.assign(new Error(`${path} did not answer within ${Math.round((opts.timeout || 20000) / 1000)} s`), { status: 0 }) : e; }
  finally { clearTimeout(timer); }
  const body = await r.json().catch(() => ({}));
  const warn = r.headers.get("x-devtoli-error");
  if (warn && body && typeof body === "object") Object.defineProperty(body, "__warning", { value: warn, enumerable: false });
  if (!r.ok) {
    const d = body.detail;
    const msg = typeof d === "string" ? d : Array.isArray(d) ? d.map((x) => `${(x.loc || []).slice(-1)[0]}: ${x.msg}`).join("; ") : `HTTP ${r.status}`;
    throw Object.assign(new Error(msg), { status: r.status });
  }
  return body;
}

export function tokenQuery(sep = "?") { return token ? `${sep}token=${encodeURIComponent(token)}` : ""; }

// A rollout retires the old instance under its streams and a reconnect that lands in the gap gets a 502/503, on which
// the browser closes an EventSource for good (readyState CLOSED). The streams below re-open themselves: 1 s between
// attempts, doubling to 10 s, back to 1 s once the stream delivers again; retry() is false once `limit` ms have passed.
function backoff(limit = Infinity) {
  let wait = 1000, timer = 0, since = 0;
  return {
    reset: () => { wait = 1000; since = 0; },
    retry: (fn) => {
      if (!since) since = Date.now();
      if (Date.now() - since > limit) return false;
      timer = setTimeout(fn, wait); wait = Math.min(wait * 2, 10000);
      return true;
    },
    cancel: () => clearTimeout(timer),
  };
}

// Live stream for one run. onEvent(type, data, id) per event, onDone(data) when the run is terminal. A lost stream is
// resumed from the last delivered id (the server replays from the store); onError fires once, after ~120 s of failures.
export function sse(runId, { after = 0, onEvent, onDone, onError } = {}) {
  const bo = backoff(120000);
  let es, last = after, done = false, closed = false;
  const handle = (e) => {
    bo.reset();
    let data = {};
    try { data = JSON.parse(e.data); } catch {}
    if (e.type === "done") { done = true; onDone?.(data); es.close(); return; }
    const id = e.lastEventId ? Number(e.lastEventId) : null;
    if (id != null) { if (id <= last) return; last = id; }
    onEvent?.(e.type, data, id);
  };
  const open = () => {
    es = new EventSource(`/api/runs/${runId}/events?after=${last}${tokenQuery("&")}`);
    for (const t of ["system", "assistant", "user", "result", "raw", "log", "error", "health", "done", "stream_event", "permission_denied", "rate_limit_event"]) es.addEventListener(t, handle);
    es.onopen = bo.reset;
    es.onerror = () => { if (!done && !closed && es.readyState === EventSource.CLOSED && !bo.retry(open)) { closed = true; onError?.(); } };
  };
  open();
  return { close: () => { closed = true; bo.cancel(); es.close(); } };
}

// The assistant's feed: every assistant message, delegation and worker completion, wherever the request came from.
// Re-opened with the same replay after a lost stream; the caller dedupes by seq.
export function feed({ onEvent, replay = 20 } = {}) {
  const bo = backoff();
  let es, closed = false;
  const handle = (e) => { bo.reset(); let data = {}; try { data = JSON.parse(e.data); } catch {} onEvent?.(e.type, data); };
  const open = () => {
    es = new EventSource(`/api/chat/events?replay=${replay}${tokenQuery("&")}`);
    for (const t of ["assistant_message", "delegated", "worker_done"]) es.addEventListener(t, handle);
    es.onopen = bo.reset;
    es.onerror = () => { if (!closed && es.readyState === EventSource.CLOSED) bo.retry(open); };
  };
  open();
  return { close: () => { closed = true; bo.cancel(); es.close(); } };
}

// Fetch the whole stream of a finished run (used to replay a thread's earlier runs).
export async function fetchEvents(runId) {
  const r = await fetch(`/api/runs/${runId}/events${tokenQuery()}`, { headers: token ? { "X-Devtoli-Token": token } : {} });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const text = await r.text();
  const out = [];
  for (const block of text.split("\n\n")) {
    const ev = {};
    for (const line of block.split("\n")) {
      if (line.startsWith("id:")) ev.id = Number(line.slice(3).trim());
      else if (line.startsWith("event:")) ev.type = line.slice(6).trim();
      else if (line.startsWith("data:")) { try { ev.data = JSON.parse(line.slice(5).trim()); } catch { ev.data = {}; } }
    }
    if (ev.type) out.push(ev);
  }
  return out;
}

export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const short = (repo) => (repo || "").split("/")[1] || repo;
export const ago = (iso) => {
  if (!iso) return "";
  const m = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
  return m < 1 ? "just now" : m < 60 ? `${m}m ago` : m < 1440 ? `${Math.round(m / 60)}h ago` : `${Math.round(m / 1440)}d ago`;
};
export const fmtCost = (n) => (n == null ? "" : `$${Number(n).toFixed(n < 0.1 ? 3 : 2)}`);
export const fmtDur = (a, b) => {
  if (!a) return "";
  const s = Math.max(0, Math.round(((b ? new Date(b) : new Date()) - new Date(a)) / 1000));
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
};

// Minimal markdown: fences, inline code, bold, links, headings, bullet/checkbox lists, paragraphs. Escapes first.
export function md(src) {
  const text = String(src ?? "");
  const parts = text.split(/```/);
  let html = "";
  parts.forEach((part, i) => {
    if (i % 2 === 1) { html += `<pre><code>${esc(part.replace(/^[a-z0-9_-]*\n/i, ""))}</code></pre>`; return; }
    const lines = esc(part).split("\n");
    let inList = false, para = [];
    const flush = () => { if (para.length) { html += `<p>${para.join("<br>")}</p>`; para = []; } };
    const inline = (l) => l.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/(^|\s)(https?:\/\/[^\s<]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
    for (const raw of lines) {
      const l = raw.replace(/\s+$/, "");
      const li = l.match(/^\s*[-*] (\[([ xX])\] )?(.*)$/);
      if (li) {
        flush();
        if (!inList) { html += "<ul>"; inList = true; }
        html += `<li>${li[1] ? `<input type="checkbox" disabled ${li[2].trim() ? "checked" : ""}> ` : ""}${inline(li[3])}</li>`;
        continue;
      }
      if (inList) { html += "</ul>"; inList = false; }
      const h = l.match(/^(#{1,3}) (.*)$/);
      if (h) { flush(); html += `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`; continue; }
      if (!l.trim()) { flush(); continue; }
      para.push(inline(l));
    }
    if (inList) html += "</ul>";
    flush();
  });
  return html;
}

let toastHook = null;
export function setToastHook(fn) { toastHook = fn; }

export function toast(text, bad = false) {
  try { toastHook?.(text, bad); } catch {}
  const el = document.createElement("div");
  el.className = `toast${bad ? " bad" : ""}`;
  if (bad) el.setAttribute("role", "alert");
  el.textContent = text;
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => el.remove(), bad ? 7000 : 3500);
}

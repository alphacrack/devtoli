// The run console: renders a run's event stream (replayed, then live), follow-ups, diff and PR actions.
import { api, esc, fetchEvents, fmtCost, fmtDur, md, sse, short, toast } from "./api.js";

const $ = (id) => document.getElementById(id);

function toolSummary(name, input = {}) {
  const i = input || {};
  switch (name) {
    case "Read": case "Write": case "Edit": case "MultiEdit": case "NotebookEdit": return i.file_path || i.notebook_path || "";
    case "Bash": return (i.command || "").split("\n")[0];
    case "Grep": return `${i.pattern || ""}${i.path ? "  in " + i.path : ""}`;
    case "Glob": return i.pattern || "";
    case "Agent": case "Task": return i.description || i.prompt?.slice(0, 80) || "";
    case "WebFetch": return i.url || "";
    case "WebSearch": return i.query || "";
    default: { const s = JSON.stringify(i); return s.length > 90 ? s.slice(0, 90) + "…" : s; }
  }
}

export function createConsole({ onRunChanged, onClose }) {
  let run = null, live = null, tools = new Map(), thread = [];
  const root = $("console"), stream = $("c-stream"), input = $("c-input"), compose = $("c-compose");

  const el = (cls, html) => { const d = document.createElement("div"); d.className = cls; d.innerHTML = html; stream.appendChild(d); return d; };
  const scroll = () => { stream.scrollTop = stream.scrollHeight; };

  function header() {
    if (!run) return;
    $("c-status").textContent = run.status;
    $("c-status").className = `pill ${run.status}`;
    $("c-title").textContent = run.title || run.id;
    const bits = [short(run.repo), run.kind === "onboard" ? "onboarding" : run.mode, run.branch, run.model, fmtCost(run.cost_usd) || null,
      run.turns ? `${run.turns} turns` : null, fmtDur(run.started_at, run.ended_at) || null, run.parent_id ? "follow-up" : null].filter(Boolean);
    $("c-sub").textContent = bits.join(" · ");
    const active = run.status === "running" || run.status === "queued";
    const agent = run.kind === "agent";
    $("c-stop").classList.toggle("hidden", !active);
    $("c-diff").classList.toggle("hidden", !(agent && run.mode === "worktree" && run.worktree));
    $("c-pr").classList.toggle("hidden", !(agent && run.mode === "worktree" && run.worktree && !active && !run.pr_url));
    $("c-prlink").classList.toggle("hidden", !run.pr_url);
    if (run.pr_url) $("c-prlink").href = run.pr_url;
    $("c-remove").classList.toggle("hidden", !(agent && run.worktree && !active));
    compose.classList.toggle("hidden", !agent);
    input.disabled = active; compose.querySelector("button").disabled = active;
    input.placeholder = active ? "Running… wait or stop it" : run.session_id ? "Follow up in this session…" : "No session to resume";
  }

  function render(type, data) {
    switch (type) {
      case "system":
        if (data.subtype === "init") el("ev sys", `session started · ${esc(data.model || "")}${data.cwd ? " · " + esc(data.cwd) : ""}${data.tools ? ` · ${data.tools} tools` : ""}`);
        else if (data.subtype === "api_retry") el("ev sys", `api retry ${data.attempt || ""}/${data.max_retries || ""}: ${esc(data.error || "")}`);
        else if (data.subtype && !String(data.subtype).startsWith("hook")) el("ev sys", `${esc(data.subtype)}`);
        break;
      case "assistant":
        for (const b of data.blocks || []) {
          if (b.type === "text" && b.text?.trim()) el("ev text", `<div class="md">${md(b.text)}</div>`);
          else if (b.type === "tool_use") {
            const d = document.createElement("details");
            d.className = "tool";
            d.innerHTML = `<summary><span class="tn">${esc(b.name)}</span><span class="ts">${esc(toolSummary(b.name, b.input))}</span><span class="tr">…</span></summary><pre>${esc(JSON.stringify(b.input, null, 2))}</pre>`;
            stream.appendChild(d);
            if (b.id) tools.set(b.id, d);
          }
        }
        break;
      case "user":
        for (const b of data.blocks || []) {
          if (b.type !== "tool_result") continue;
          const d = tools.get(b.tool_use_id);
          const content = (b.content || "").trim();
          if (d) {
            const tr = d.querySelector(".tr");
            tr.textContent = b.is_error ? "error" : `${content.split("\n").length} lines`;
            tr.classList.toggle("bad", !!b.is_error);
            const pre = document.createElement("pre");
            pre.className = "result";
            pre.textContent = content || "(empty)";
            d.appendChild(pre);
          } else el("ev raw", esc(content));
        }
        break;
      case "result": {
        const bits = [`<span class="pill ${data.is_error ? "bad" : "good"}">${esc(data.subtype || "result")}</span>`, fmtCost(data.total_cost_usd) && `cost ${fmtCost(data.total_cost_usd)}`,
          data.num_turns && `${data.num_turns} turns`, data.duration_ms && `${Math.round(data.duration_ms / 1000)}s`].filter(Boolean);
        el("result-foot", bits.map((b) => `<span>${b}</span>`).join(""));
        if (data.structured_output?.summary) el("ev text", `<div class="md">${md(data.structured_output.summary)}</div>`);
        break;
      }
      case "log": el("ev log", esc(data.line)); break;
      case "rate_limit_event": el("ev sys", `rate limit: ${esc(JSON.stringify(data))}`); break;
      case "permission_denied": el("ev error", `permission denied: ${esc(JSON.stringify(data))}`); break;
      case "raw": el("ev raw", esc(data.line)); break;
      case "error": el("ev error", esc(data.message)); break;
      case "health": {
        const rows = Object.entries(data).filter(([k]) => k !== "score").map(([k, v]) =>
          `<div><span class="${v.ok === true ? "ok" : v.ok === false ? "no" : "na"}">${v.ok === true ? "✓" : v.ok === false ? "✗" : "○"}</span><span><b>${esc(k)}</b> ${esc(v.detail)}</span></div>`);
        el("health", `<div><span></span><span><b>Health: ${esc(data.score)}</b></span></div>${rows.join("")}`);
        break;
      }
      default: break;
    }
    scroll();
  }

  function stopLive() { live?.close(); live = null; }

  async function playFinished(id) {
    const evs = await fetchEvents(id);
    for (const e of evs) if (e.type !== "done") render(e.type, e.data || {});
  }

  function watch(id) {
    stopLive();
    live = sse(id, {
      onEvent: (t, d) => render(t, d),
      onDone: async (d) => {
        live = null;
        if (d.error && !stream.querySelector(".ev.error")) render("error", { message: d.error });
        run = await api(`/api/runs/${id}`);
        header();
        onRunChanged?.(run);
        toast(`${run.title || run.id}: ${run.status}${run.cost_usd ? " · " + fmtCost(run.cost_usd) : ""}`, run.status === "failed");
      },
      onError: () => el("ev sys", "stream closed"),
    });
  }

  async function open(id, { append = false } = {}) {
    run = await api(`/api/runs/${id}`);
    if (!append) { stream.innerHTML = ""; tools = new Map(); thread = []; }
    root.classList.remove("hidden");
    document.querySelector(".side").classList.add("open");
    header();
    stopLive();
    const children = run.children || [];
    if (children.length) {
      // Thread: replay the parent and earlier follow-ups, then watch the latest one live.
      await playFinished(run.id);
      for (const c of children.slice(0, -1)) { el("ev sys", `↳ follow-up: ${esc(c.prompt)}`); await playFinished(c.id); }
      const last = children[children.length - 1];
      el("ev sys", `↳ follow-up: ${esc(last.prompt)}`);
      watch(last.id);
      run = await api(`/api/runs/${last.id}`);
      header();
    } else {
      if (append) el("ev sys", `↳ follow-up: ${esc(run.prompt)}`);
      watch(run.id);
    }
    thread.push(run.id);
  }

  function close() { stopLive(); run = null; root.classList.add("hidden"); document.querySelector(".side").classList.remove("open"); onClose?.(); }

  compose.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || !run) return;
    input.value = "";
    try {
      const child = await api(`/api/runs/${run.id}/message`, { method: "POST", body: JSON.stringify({ message: text }) });
      await open(child.id, { append: true });
      onRunChanged?.(child);
    } catch (err) { toast(err.message, true); }
  });
  $("c-stop").addEventListener("click", async () => { if (run) { try { await api(`/api/runs/${run.id}/stop`, { method: "POST" }); } catch (err) { toast(err.message, true); } } });
  $("c-close").addEventListener("click", close);
  $("c-remove").addEventListener("click", async () => {
    if (!run || !confirm(`Remove the worktree for "${run.title}"? The run record and any PR stay.`)) return;
    try { await api(`/api/runs/${run.id}`, { method: "DELETE" }); run = await api(`/api/runs/${run.id}`); header(); toast("worktree removed"); onRunChanged?.(run); }
    catch (err) { toast(err.message, true); }
  });
  $("c-diff").addEventListener("click", async () => {
    if (!run) return;
    try {
      const d = await api(`/api/runs/${run.id}/diff`);
      $("d-base").textContent = `vs ${d.base}${d.uncommitted ? " · includes uncommitted changes" : ""}`;
      $("d-stat").textContent = d.stat || "(no changes)";
      $("d-patch").innerHTML = (d.patch || "").split("\n").map((l) => {
        const cls = l.startsWith("+++") || l.startsWith("---") ? "" : l.startsWith("diff --git") ? "file" : l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "";
        return `<span class="${cls}">${esc(l)}</span>`;
      }).join("");
      $("dlg-diff").showModal();
    } catch (err) { toast(err.message, true); }
  });
  $("c-pr").addEventListener("click", () => {
    if (!run) return;
    const f = $("form-pr");
    f.title.value = run.title || "";
    f.body.value = (run.result && run.result.result) || "";
    $("pr-err").textContent = "";
    $("dlg-pr").showModal();
    f.title.focus();
  });
  $("form-pr").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!run) return;
    const f = e.target, btn = f.querySelector(".primary");
    btn.disabled = true;
    try {
      const r = await api(`/api/runs/${run.id}/pr`, { method: "POST", body: JSON.stringify({ title: f.title.value, body: f.body.value }) });
      $("dlg-pr").close();
      run = await api(`/api/runs/${run.id}`); header(); toast(`PR opened: ${r.url}`); onRunChanged?.(run);
    } catch (err) { $("pr-err").textContent = err.message; } finally { btn.disabled = false; }
  });

  return { open, close, current: () => run };
}

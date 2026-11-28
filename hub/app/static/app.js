// devtoli cockpit: repos rail with health, needs-you inbox, pipeline board, runs table, run console, launch /
// delegate / onboard dialogs, command palette, assistant chat.
import { ago, api, esc, feed, fmtCost, fmtDur, md, short, sse, toast } from "./api.js";
import { createConsole } from "./console.js";
import { createVoice } from "./voice.js";

const $ = (id) => document.getElementById(id);
const state = { health: null, repos: [], overview: null, runs: [], inbox: [], repo: null, run: null, tab: "pipeline", errors: {} };
const consoleUI = createConsole({ onRunChanged: () => refreshSoon(), onClose: () => { state.run = null; writeHash(); renderRuns(); } });

// ---------- loading ----------
// One refresh at a time: callers that arrive while one is running share it (and ask for one more pass right after,
// so nothing that happened meanwhile is missed). Nothing is polled while the tab is hidden.
let loading = null, loadAgain = false;
async function loadAll() {
  if (loading) { loadAgain = true; return loading; }
  loading = (async () => {
    do {
      loadAgain = false;
      const [repos, overview, runs, inbox] = await Promise.allSettled([api("/api/repos"), api("/api/overview"), api("/api/runs?limit=200"), api("/api/inbox")]);
      state.errors = {};
      if (repos.status === "fulfilled") { state.repos = repos.value; if (repos.value.__warning) state.errors.repos = repos.value.__warning; } else state.errors.repos = repos.reason.message;
      if (overview.status === "fulfilled") state.overview = overview.value; else state.errors.overview = overview.reason.message;
      if (runs.status === "fulfilled") state.runs = runs.value; else state.errors.runs = runs.reason.message;
      if (inbox.status === "fulfilled") state.inbox = inbox.value; else state.errors.inbox = inbox.reason.message;
      renderAll();
    } while (loadAgain);
  })().finally(() => { loading = null; });
  return loading;
}
let refreshTimer = 0;
function refreshSoon(ms = 300) { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => loadAll().then(pollLive), ms); }
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") loadAll().then(pollLive); });

function renderAll() { renderInbox(); renderRail(); renderPipeline(); renderRuns(); renderPrs(); renderFilter(); renderWorld(); }

// ---------- the 3D world (lazy: Three.js loads when the tab is first opened) ----------
let world = null, worldLoading = null;
async function ensureWorld() {
  if (world) return world;
  if (!worldLoading) worldLoading = import("./world.js").then((m) => { world = m.createWorld($("world"), { onSelect: selectRun }); world.update(state); window.devtoliWorld = world; return world; }).catch((e) => { toast(`3D world failed to load: ${e.message}`, true); worldLoading = null; });
  return worldLoading;
}
function renderWorld() { world?.update(state); }
// live lines for speech bubbles while the World tab is open (cheap: one request every 3 s)
let liveTimer = 0;
async function pollLive() {
  if (!world || state.tab !== "world") return;
  try { world.live(await api("/api/runs/live")); } catch {}
}
setInterval(() => { if (state.tab === "world" && document.visibilityState === "visible") pollLive(); }, 3000);
const inRepo = (x) => !state.repo || x.repo === state.repo;

// ---------- needs-you inbox ----------
const KIND = { approve: "approve", answer: "answer", run_failed: "run failed", run_blocked: "run blocked", ci_failed: "CI failed", pr_review: "review PR", github_error: "GitHub", service_down: "service down", cockpit_update: "update" };
const DISMISSABLE = new Set(["ci_failed", "pr_review", "run_failed", "run_blocked"]);
let lastInboxKey = null;
function renderInbox() {
  const box = $("inbox"), items = state.inbox;
  const key = items.map((i) => i.kind + ":" + (i.ref || i.run_id)).sort().join("|");
  if (lastInboxKey !== null && key !== lastInboxKey && items.length) voice?.announce(`${items.length} thing${items.length === 1 ? "" : "s"} need you.`);
  lastInboxKey = key;
  box.classList.toggle("empty", !items.length);
  if (state.errors.inbox) { $("inbox-items").innerHTML = `<span class="err">${esc(state.errors.inbox)}</span>`; return; }
  $("inbox-items").innerHTML = items.length ? items.map((it, i) => `
    <button class="inbox-item ${esc(it.kind)}" data-i="${i}" title="${esc(it.detail || it.title)}"><span class="k">${KIND[it.kind] || esc(it.kind)}</span>
      <span>${esc(it.kind.startsWith("run_") || it.kind === "ci_failed" ? short(it.repo) : (it.ref || "").replace(it.repo, short(it.repo)))}</span> <span class="muted">${esc(it.title).slice(0, 48)}</span>${DISMISSABLE.has(it.kind) ? `<span class="x" data-dismiss="${esc(it.key)}" title="hide for a day">✕</span>` : ""}</button>`).join("")
    : `<span>Nothing waiting on you.</span>`;
}
$("inbox-items").addEventListener("click", async (e) => {
  const x = e.target.closest("[data-dismiss]");
  if (x) { e.stopPropagation(); try { await api("/api/inbox/dismiss", { method: "POST", body: JSON.stringify({ key: x.dataset.dismiss }) }); loadAll(); } catch (err) { toast(err.message, true); } return; }
  const b = e.target.closest("[data-i]");
  if (!b) return;
  const it = state.inbox[Number(b.dataset.i)];
  if (it.kind === "github_error" || it.kind === "service_down" || it.kind === "cockpit_update") { toast(`${it.title}. ${it.detail || ""}`, it.kind !== "cockpit_update"); return; }
  if (it.kind === "approve" || it.kind === "answer") openIssue(it.repo, it.number);
  else if (it.run_id) consoleUI.open(it.run_id);
  else if (it.url) window.open(it.url, "_blank", "noopener");
});

// ---------- repos rail ----------
function renderRail() {
  const repos = state.repos;
  $("repo-count").textContent = repos.length;
  $("scope").textContent = repos.length ? `${repos.filter((r) => r.onboarded).length}/${repos.length} onboarded` : "";
  const rows = repos.map((r) => `
    <li data-repo="${esc(r.full_name)}" class="${state.repo === r.full_name ? "sel" : ""}">
      <i class="dot ${esc(r.score)}" data-health="${esc(r.full_name)}" title="${esc(r.score)} · click for details"></i>
      <span class="name"><span class="owner">${esc(r.full_name.split("/")[0])}/</span>${esc(short(r.full_name))}</span>
      <span class="meta">${r.running ? `<span class="n run">${r.running} run</span>` : ""}${r.waiting ? `<span class="n wait">${r.waiting} wait</span>` : ""}${!r.onboarded ? `<button class="small onb" data-onboard="${esc(r.full_name)}">Onboard</button>` : ""}</span>
    </li>`);
  $("repos").innerHTML = (state.errors.repos ? `<li class="err">${esc(state.errors.repos)}</li>` : "") +
    `<li data-repo="" class="all ${state.repo ? "" : "sel"}"><i class="dot" style="visibility:hidden"></i><span class="name">All repos</span><span class="meta"></span></li>` + rows.join("");
}
$("repos").addEventListener("click", async (e) => {
  const onb = e.target.closest("[data-onboard]");
  if (onb) { e.stopPropagation(); return startOnboard(onb.dataset.onboard); }
  const dot = e.target.closest("[data-health]");
  if (dot) { e.stopPropagation(); return showHealth(dot, dot.dataset.health); }
  const li = e.target.closest("[data-repo]");
  if (!li) return;
  state.repo = li.dataset.repo || null;
  renderAll();
});

let pop = null;
function closePop() { pop?.remove(); pop = null; }
document.addEventListener("click", (e) => { if (pop && !pop.contains(e.target)) closePop(); });
function showHealth(anchor, full) {
  closePop();
  const r = state.repos.find((x) => x.full_name === full);
  if (!r) return;
  const h = r.health || {};
  const rows = Object.entries(h).filter(([k]) => k !== "score").map(([k, v]) =>
    `<div><span class="${v.ok === true ? "ok" : v.ok === false ? "no" : "na"}">${v.ok === true ? "✓" : v.ok === false ? "✗" : "○"}</span><span><b>${esc(k)}</b> ${esc(v.detail || "")}</span></div>`).join("");
  pop = document.createElement("div");
  pop.className = "health-pop";
  pop.innerHTML = `<div><span></span><span><b>${esc(full)}</b> · ${esc(r.score)}</span></div>${rows}
    <div style="display:flex;gap:6px;margin-top:8px;grid-template-columns:none"><button class="small" data-act="recheck">Re-check</button><button class="small" data-act="onboard">${r.onboarded ? "Onboard again" : "Onboard"}</button><code class="muted" style="font-size:11px;align-self:center;overflow:hidden;text-overflow:ellipsis">${esc(r.path)}</code></div>`;
  const rect = anchor.getBoundingClientRect();
  pop.style.left = `${Math.min(rect.left, window.innerWidth - 340)}px`;
  pop.style.top = `${rect.bottom + 6}px`;
  document.body.appendChild(pop);
  pop.querySelector('[data-act="recheck"]').onclick = async () => { try { await api(`/api/repos/${full}/health`, { method: "POST" }); toast("health re-checked"); closePop(); loadAll(); } catch (err) { toast(err.message, true); } };
  pop.querySelector('[data-act="onboard"]').onclick = () => { closePop(); startOnboard(full); };
}

// ---------- tabs + filter ----------
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => setTab(t.dataset.tab)));
function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
  document.querySelectorAll(".tabpane").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
  if (tab === "world") ensureWorld().then((w) => { w?.setActive(true); pollLive(); }); else world?.setActive(false);
  writeHash();
}
// The URL keeps your place (#tab=runs&run=<id>&repo=<name>): a reload or a shared link lands where you were.
let applyingHash = false;
function writeHash() {
  if (applyingHash) return;
  const q = new URLSearchParams();
  if (state.tab && state.tab !== "pipeline") q.set("tab", state.tab);
  if (state.run) q.set("run", state.run);
  if (state.repo) q.set("repo", state.repo);
  const h = q.toString() ? "#" + q.toString() : "";
  if (location.hash !== h) history.replaceState(null, "", location.pathname + h);
}
function applyHash() {
  const q = new URLSearchParams(location.hash.replace(/^#/, ""));
  applyingHash = true;
  try {
    const tab = q.get("tab"); if (tab && document.querySelector(`.tab[data-tab="${tab}"]`)) setTab(tab);
    const repo = q.get("repo"); if (repo !== (state.repo || null)) { state.repo = repo || null; renderAll(); }
    const run = q.get("run"); if (run && run !== state.run) selectRun(run);
  } finally { applyingHash = false; }
}
window.addEventListener("hashchange", applyHash);
function renderFilter() {
  writeHash();
  $("filter").innerHTML = state.repo ? `filter: ${esc(state.repo)} <button class="small" id="clear-filter">✕</button>` : "";
  $("clear-filter")?.addEventListener("click", () => { state.repo = null; renderAll(); });
}

// ---------- pipeline board ----------
function card(i, buttons) {
  return `<li class="card" data-repo="${esc(i.repo)}" data-n="${i.number}">
    <span class="id">${esc(short(i.repo))}#${i.number}</span>
    <span class="t">${esc(i.title)}</span>
    <span class="sub">${ago(i.updated)}${i.assignee ? " · " + esc(i.assignee) : ""}</span>
    ${buttons ? `<div class="btns">${buttons}</div>` : ""}
  </li>`;
}
function renderPipeline() {
  const o = state.overview;
  if (!o) { if (state.errors.overview) $("backlog").innerHTML = `<li class="err">${esc(state.errors.overview)}</li>`; return; }
  const buttonsFor = {
    ready: `<button class="approve" data-d="approve">Approve</button><button class="reject" data-d="reject">Reject</button>`,
    blocked: `<button class="small" data-d="retry">Re-run spec</button>`,
  };
  let total = 0;
  document.querySelectorAll(".pipeline .col").forEach((col) => {
    const items = (o.pipeline[col.dataset.stage] || []).filter(inRepo);
    total += items.length;
    col.querySelector("ul").innerHTML = items.length ? items.map((i) => card(i, buttonsFor[col.dataset.stage])).join("") : `<li class="empty">—</li>`;
  });
  $("pipe-count").textContent = total;
  const backlog = o.backlog.filter(inRepo);
  $("backlog").innerHTML = (o.errors?.issues ? `<li class="err">${esc(o.errors.issues)}</li>` : "") + (backlog.length ? backlog.map((i) => `
    <li data-repo="${esc(i.repo)}" data-n="${i.number}"><span class="id">${esc(short(i.repo))}#${i.number}</span>
      <div><a class="title" href="#" data-open-issue>${esc(i.title)}</a><div class="sub">${esc(i.labels.join(", "))} · ${ago(i.updated)}</div></div>
      <span class="btns"><button class="small" data-d="spec">Spec it</button><button class="small" data-local>Run locally</button></span></li>`).join("")
    : `<li class="empty">No stories waiting. Delegate one (D) or open an issue with the "User story" template.</li>`);
  $("backlog-count").textContent = backlog.length;
}
document.querySelector(".center").addEventListener("click", async (e) => {
  const holder = e.target.closest("[data-repo][data-n]");
  if (!holder) return;
  const repo = holder.dataset.repo, n = Number(holder.dataset.n);
  const b = e.target.closest("button[data-d]");
  if (b) { e.preventDefault(); return decide(repo, n, b.dataset.d, b); }
  if (e.target.closest("[data-local]")) {
    e.preventDefault();
    const issue = state.overview.backlog.find((i) => i.repo === repo && i.number === n);
    return openLaunch({ repo, prompt: `Implement GitHub issue #${n}: ${issue?.title || ""}\n\nRead the issue first with \`gh issue view ${n}\` (story, acceptance criteria, out of scope). Implement it with tests, commit with messages ending in (#${n}). Do not push.` });
  }
  if (e.target.closest(".card") || e.target.closest("[data-open-issue]")) { e.preventDefault(); openIssue(repo, n); }
});
async function decide(repo, n, d, btn) {
  let reason = "";
  if (d === "reject") { reason = prompt("Why? (posted as a comment on the issue)") || ""; if (!reason) return; }
  if (btn) btn.disabled = true;
  try {
    const r = await api(`/api/issues/${repo}/${n}/${d}`, { method: "POST", body: JSON.stringify({ reason }) });
    toast(`${d} ${short(repo)}#${n}: −${r.removed.join(",") || "∅"} +${r.added.join(",")}`);
  } catch (err) { toast(`${d} failed: ${err.message}`, true); }
  $("dlg-issue").close();
  loadAll();
}

// ---------- issue drawer ----------
async function openIssue(repo, n) {
  const dlg = $("dlg-issue");
  $("i-title").textContent = `${short(repo)}#${n}`;
  $("i-meta").textContent = "loading…"; $("i-body").innerHTML = ""; $("i-comments").innerHTML = ""; $("i-actions").innerHTML = "";
  dlg.showModal();
  try {
    const i = await api(`/api/issues/${repo}/${n}`);
    $("i-title").textContent = `${short(repo)}#${n} · ${i.title}`;
    $("i-meta").innerHTML = `${i.labels.map((l) => `<span class="pill">${esc(l)}</span>`).join(" ")} · ${ago(i.updated)} · <a href="${esc(i.url)}" target="_blank" rel="noopener">open on GitHub ↗</a>`;
    $("i-body").innerHTML = i.body ? md(i.body) : `<p class="muted">No description.</p>`;   // md() has no italics
    $("i-comments").innerHTML = i.comments.length ? i.comments.slice().reverse().map((c) => `<div class="comment"><div class="who">${esc(c.author)} · ${ago(c.created)}</div><div class="md">${md(c.body)}</div></div>`).join("") : `<p class="muted">No comments yet.</p>`;
    const acts = [];
    if (i.stage === "ready") acts.push(`<button class="reject" data-d="reject">Reject</button><button class="approve" data-d="approve">Approve → build</button>`);
    else if (i.stage === "blocked") acts.push(`<button class="small" data-d="retry">Answered — re-run spec</button>`);
    else if (!i.stage && i.isStory) acts.push(`<button class="small" data-d="spec">Spec it</button>`);
    $("i-actions").innerHTML = `<button class="small" data-local-issue>Run locally</button>` + acts.join("");
    $("i-actions").querySelectorAll("[data-d]").forEach((b) => b.addEventListener("click", () => decide(repo, n, b.dataset.d, b)));
    $("i-actions").querySelector("[data-local-issue]").addEventListener("click", () => { dlg.close(); openLaunch({ repo, prompt: `Implement GitHub issue #${n}: ${i.title}\n\n${i.body || ""}\n\nImplement with tests, commit with messages ending in (#${n}). Do not push.` }); });
  } catch (err) { $("i-meta").innerHTML = `<span class="err">${esc(err.message)}</span>`; }
}

// ---------- runs table ----------
function renderRuns() {
  const runs = state.runs.filter(inRepo);
  const running = state.runs.filter((r) => r.status === "running" || r.status === "queued").length;
  $("runs-badge").textContent = running || "";
  $("run-total").textContent = `${runs.length}${state.runs.length !== runs.length ? ` of ${state.runs.length}` : ""} · ${fmtCost(runs.reduce((a, r) => a + (r.cost_usd || 0), 0)) || "$0"} total`;
  $("runs-body").innerHTML = runs.length ? runs.map((r) => `
    <tr data-run="${r.id}" class="${state.run === r.id ? "sel" : ""}">
      <td><span class="pill ${esc(r.status)}">${esc(r.status)}</span></td>
      <td class="mono">${esc(short(r.repo))}</td>
      <td class="title" title="${esc(r.prompt || "")}">${r.parent_id ? "↳ " : ""}${esc(r.title || r.id)}</td>
      <td class="mono">${esc(r.kind === "onboard" ? "onboard" : r.kind === "chat" ? "chat" : r.mode)}${r.pr_url ? ' <a href="' + esc(r.pr_url) + '" target="_blank" rel="noopener" title="PR">↗</a>' : ""}</td>
      <td class="mono">${esc(r.model || "")}</td>
      <td class="mono">${fmtCost(r.cost_usd)}</td>
      <td class="mono">${fmtDur(r.started_at, r.ended_at)}</td>
      <td class="mono">${ago(r.created_at)}</td>
    </tr>`).join("") : `<tr><td colspan="8" class="empty">No runs yet. Launch one (L).</td></tr>`;
}
$("runs-body").addEventListener("click", (e) => {
  if (e.target.closest("a")) return;
  const tr = e.target.closest("[data-run]");
  if (tr) selectRun(tr.dataset.run);
});
async function selectRun(id) {
  state.run = id;
  writeHash();
  renderRuns();
  try { await consoleUI.open(id); } catch (err) { toast(err.message, true); }
}

// ---------- PRs & CI ----------
function renderPrs() {
  const o = state.overview;
  if (!o) return;
  const pulls = o.pulls.filter(inRepo), ci = o.runs.filter(inRepo);
  $("prs").innerHTML = pulls.length ? pulls.map((p) => `
    <li><span class="id">${esc(short(p.repo))}!${p.number}</span>
      <div><a class="title" href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.title)}</a>
        <div class="sub">${esc(p.head)} → ${esc(p.base)} · ${esc(p.author)}</div></div>
      <span class="pill ${p.agent ? "run" : ""}">${p.isDraft ? "draft" : p.agent ? "agent" : ago(p.updated)}</span></li>`).join("") : `<li class="empty">No open PRs.</li>`;
  $("pr-count").textContent = pulls.length;
  $("ci").innerHTML = ci.length ? ci.map((r) => {
    const res = r.conclusion || r.status;
    const cls = res === "success" ? "good" : res === "failure" ? "bad" : res === "in_progress" || res === "queued" ? "run" : "warn";
    return `<li><span class="id">${esc(short(r.repo))}</span>
      <div><a class="title" href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.name)}</a>
        <div class="sub">${esc(r.branch)} · ${esc(r.event)} · ${ago(r.updated)}</div></div>
      <span class="pill ${cls}">${esc(res)}</span></li>`;
  }).join("") : `<li class="empty">No recent runs.</li>`;
  $("ci-count").textContent = ci.length;
  for (const [k, v] of Object.entries(o.errors || {})) { const el = { pulls: "prs", runs: "ci" }[k]; if (el) $(el).innerHTML = `<li class="err">${esc(v)}</li>`; }
}

// ---------- dialogs ----------
document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
document.querySelectorAll("dialog form").forEach((f) => f.addEventListener("keydown", (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); f.requestSubmit(); } }));
const fillSelect = (sel, repos, chosen) => { sel.innerHTML = repos.map((r) => `<option value="${esc(r)}" ${r === chosen ? "selected" : ""}>${esc(r)}</option>`).join(""); };
const onboarded = () => state.repos.filter((r) => r.onboarded).map((r) => r.full_name);

function openLaunch({ repo = state.repo, prompt = "" } = {}) {
  const f = $("form-launch");
  const list = onboarded();
  if (!list.length) { toast("No onboarded repos yet. Onboard one first (O).", true); return openOnboard(); }
  fillSelect(f.repo, list, list.includes(repo) ? repo : list[0]);
  f.prompt.value = prompt;
  $("launch-err").textContent = "";
  $("dlg-launch").showModal();
  f.prompt.focus();
}
$("form-launch").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, d = Object.fromEntries(new FormData(f));
  if (d.mode === "github") { $("dlg-launch").close(); return openDelegate({ repo: d.repo, title: d.prompt.split("\n")[0].slice(0, 80), story: d.prompt }); }
  const body = { repo: d.repo, prompt: d.prompt, mode: d.mode, permission_mode: d.permission_mode, max_turns: Number(d.max_turns) || 40 };
  if (d.engine) body.engine = d.engine;
  if (d.model) body.model = d.model;
  if (d.effort) body.effort = d.effort;
  if (d.budget_usd) body.budget_usd = Number(d.budget_usd);
  const btn = f.querySelector(".primary"); btn.disabled = true;
  try {
    const run = await api("/api/runs", { method: "POST", body: JSON.stringify(body) });
    $("dlg-launch").close(); f.prompt.value = "";
    toast(`launched ${run.title} on ${short(run.repo)}`);
    setTab("runs"); await loadAll(); selectRun(run.id);
  } catch (err) { $("launch-err").textContent = err.message; } finally { btn.disabled = false; }
});

function openDelegate({ repo = state.repo, title = "", story = "" } = {}) {
  const f = $("form-delegate");
  const list = state.repos.map((r) => r.full_name);
  if (!list.length) return toast("No repos in scope yet.", true);
  fillSelect(f.repo, list, list.includes(repo) ? repo : list[0]);
  f.title.value = title; f.story.value = story;
  $("delegate-err").textContent = "";
  $("dlg-delegate").showModal();
  (title ? f.story : f.title).focus();
}
$("form-delegate").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, d = Object.fromEntries(new FormData(f));
  const body = { repo: d.repo, title: d.title, story: d.story, acceptance: d.acceptance.split("\n").map((s) => s.trim()).filter(Boolean), out_of_scope: d.out_of_scope, notes: d.notes, route: d.route };
  if (d.route === "local" && !onboarded().includes(d.repo)) { $("delegate-err").textContent = `${d.repo} is not onboarded; route it to GitHub or onboard it first.`; return; }
  const btn = f.querySelector(".primary"); btn.disabled = true;
  try {
    const r = await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
    $("dlg-delegate").close(); f.reset();
    if (r.issue) { toast(`${short(r.issue.repo)}#${r.issue.number} created → writing spec`); setTab("pipeline"); await loadAll(); }
    else { toast(`launched ${r.run.title}`); setTab("runs"); await loadAll(); selectRun(r.run.id); }
  } catch (err) { $("delegate-err").textContent = err.message; } finally { btn.disabled = false; }
});

function openOnboard(repo = "") {
  const f = $("form-onboard");
  $("repo-options").innerHTML = state.repos.filter((r) => !r.onboarded).map((r) => `<option value="${esc(r.full_name)}">`).join("");
  f.repo.value = repo;
  const show = () => { $("onboard-path").textContent = `${state.health?.workspace || "~/devtoli/repos"}/${f.repo.value || "owner/name"}`; };
  f.repo.oninput = show; show();
  $("onboard-err").textContent = "";
  $("dlg-onboard").showModal();
  f.repo.focus();
}
$("form-onboard").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const btn = f.querySelector(".primary"); btn.disabled = true;
  try { await startOnboard(f.repo.value.trim()); $("dlg-onboard").close(); }
  catch (err) { $("onboard-err").textContent = err.message; } finally { btn.disabled = false; }
});
async function startOnboard(full) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(full)) throw new Error("use owner/name");
  const r = await api(`/api/repos/${full}/onboard`, { method: "POST" });
  toast(`onboarding ${full}…`);
  setTab("runs"); await loadAll(); selectRun(r.run_id);
}

$("btn-launch").addEventListener("click", () => openLaunch());
$("btn-delegate").addEventListener("click", () => openDelegate());
$("btn-onboard").addEventListener("click", () => openOnboard());
$("refresh").addEventListener("click", loadAll);

// ---------- command palette ----------
let palItems = [], palIdx = 0;
function paletteItems() {
  const items = [
    { k: "action", label: "Launch agent", run: () => openLaunch() },
    { k: "action", label: "Delegate task", run: () => openDelegate() },
    { k: "action", label: "Onboard repo", run: () => openOnboard() },
    { k: "action", label: "Refresh", run: loadAll },
    { k: "view", label: "Pipeline", run: () => setTab("pipeline") }, { k: "view", label: "Runs", run: () => setTab("runs") }, { k: "view", label: "PRs & CI", run: () => setTab("prs") }, { k: "view", label: "World (3D)", run: () => setTab("world") },
    { k: "view", label: "All repos (clear filter)", run: () => { state.repo = null; renderAll(); } },
  ];
  for (const it of state.inbox) {
    if (it.kind === "approve") items.push({ k: "approve", label: `Approve ${it.ref}: ${it.title}`, run: () => openIssue(it.repo, it.number) });
    else if (it.kind === "answer") items.push({ k: "answer", label: `Answer ${it.ref}: ${it.title}`, run: () => openIssue(it.repo, it.number) });
    else if (it.run_id) items.push({ k: "run", label: `${KIND[it.kind]}: ${it.title}`, run: () => selectRun(it.run_id) });
    else items.push({ k: it.kind === "ci_failed" ? "ci" : "pr", label: it.title, run: () => window.open(it.url, "_blank", "noopener") });
  }
  for (const r of state.repos) {
    items.push({ k: "repo", label: `Filter: ${r.full_name}`, run: () => { state.repo = r.full_name; renderAll(); } });
    if (r.onboarded) items.push({ k: "launch", label: `Launch agent on ${r.full_name}`, run: () => openLaunch({ repo: r.full_name }) });
    else items.push({ k: "onboard", label: `Onboard ${r.full_name}`, run: () => startOnboard(r.full_name) });
    items.push({ k: "task", label: `Delegate task to ${r.full_name}`, run: () => openDelegate({ repo: r.full_name }) });
  }
  for (const r of state.runs.slice(0, 40)) items.push({ k: r.status, label: `Open run: ${r.title} (${short(r.repo)})`, run: () => selectRun(r.id) });
  for (const i of state.overview?.issues || []) items.push({ k: i.stage || "issue", label: `${short(i.repo)}#${i.number} ${i.title}`, run: () => openIssue(i.repo, i.number) });
  return items;
}
function openPalette() { $("pal-input").value = ""; renderPalette(); $("dlg-palette").showModal(); $("pal-input").focus(); }
function renderPalette() {
  const q = $("pal-input").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  palItems = paletteItems().filter((it) => q.every((t) => it.label.toLowerCase().includes(t))).slice(0, 14);
  palIdx = Math.min(palIdx, Math.max(0, palItems.length - 1));
  $("pal-list").innerHTML = palItems.map((it, i) => `<li data-i="${i}" class="${i === palIdx ? "active" : ""}"><span class="k">${esc(it.k)}</span>${esc(it.label)}</li>`).join("") || `<li class="muted">No matches</li>`;
}
$("pal-input").addEventListener("input", () => { palIdx = 0; renderPalette(); });
$("pal-input").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { palIdx = Math.min(palIdx + 1, palItems.length - 1); renderPalette(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { palIdx = Math.max(palIdx - 1, 0); renderPalette(); e.preventDefault(); }
  else if (e.key === "Enter") { e.preventDefault(); const it = palItems[palIdx]; if (it) { $("dlg-palette").close(); it.run(); } }
});
$("pal-list").addEventListener("click", (e) => { const li = e.target.closest("[data-i]"); if (li) { $("dlg-palette").close(); palItems[Number(li.dataset.i)].run(); } });
$("btn-palette").addEventListener("click", openPalette);
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); return openPalette(); }
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName) || document.querySelector("dialog[open]");
  if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
  const shortcut = { l: () => openLaunch(), d: () => openDelegate(), o: () => openOnboard(), r: loadAll }[e.key];
  if (shortcut) { e.preventDefault(); shortcut(); }  // preventDefault so the key does not land in the field the dialog focuses
});

// ---------- assistant chat ----------
function addMsg(kind, text) {
  const el = document.createElement("div");
  el.className = `msg ${kind}`;
  el.textContent = text;
  $("log").appendChild(el);
  $("log").scrollTop = $("log").scrollHeight;
  return el;
}
// Each message becomes a chat run streamed live; the input never blocks, so you can keep talking while it works.
const chatRuns = new Map();  // run id -> { bubble, text, stream }
function chatState() {
  const n = [...chatRuns.values()].filter((c) => !c.done).length;
  $("chat-state").textContent = n ? `${n} working` : "claude -p";
}
// A gateway rollout answers 503, or 502 after refused connections (nothing was sent), for a moment: the message is retried
// before it is given up. A 502 of another kind may have reached the jobs instance, so it is not retried (no duplicate run).
const lostInRollout = (e) => e.status === 503 || (e.status === 502 && /Connect(Error|Timeout)/.test(e.message)) || e instanceof TypeError;
async function sendChat(text) {
  addMsg("me", text.replace(/^\(voice\) /, ""));
  const bubble = addMsg("bot", "…");
  let r;
  for (let tries = 0; ; tries++) {
    try { r = await api("/api/chat", { method: "POST", body: JSON.stringify({ message: text }) }); break; }
    catch (e) {
      if (lostInRollout(e) && tries < 3) { await new Promise((res) => setTimeout(res, 1500)); continue; }
      bubble.textContent = e.message;
      if (typeof voice !== "undefined" && voice) voice.sayAssistant("Sorry, that message did not reach the cockpit. Please say it again.");  // a hands-free user is not looking at the bubble
      throw e;
    }
  }
  if (r.parallel) { const tag = document.createElement("div"); tag.className = "sub"; tag.textContent = "side agent (the main conversation is still working)"; bubble.appendChild(tag); }
  const entry = { bubble, text: "", done: false, tools: 0 };
  chatRuns.set(r.run_id, entry);
  chatState();
  loadAll();
  return new Promise((resolve) => {
    const finish = (reply) => { entry.done = true; chatState(); loadAll(); resolve(reply); };
    sse(r.run_id, {
      onEvent: (type, data) => {
        if (type === "assistant") {
          for (const b of data.blocks || []) {
            if (b.type === "text" && b.text?.trim()) { entry.text += (entry.text ? "\n\n" : "") + b.text; renderBubble(entry); }
            else if (b.type === "tool_use") { entry.tools++; const i = b.input || {}; const what = i.file_path || i.path || i.command || i.pattern || ""; renderBubble(entry, `${b.name}${what ? " " + what.slice(0, 70) : ""}`); }
          }
        } else if (type === "error") renderBubble(entry, null, data.message);
      },
      onDone: (d) => {
        if (d.status === "done" && entry.text) renderBubble(entry);
        else if (d.error || d.status !== "done") renderBubble(entry, null, d.error || `assistant ${d.status}`);
        if (d.cost_usd != null) { const c = document.createElement("div"); c.className = "sub"; c.textContent = `${fmtCost(d.cost_usd)} · ${entry.tools} tool call${entry.tools === 1 ? "" : "s"}`; entry.bubble.appendChild(c); }
        finish(entry.text);
      },
      onError: () => finish(entry.text),
    });
  });
}
function renderBubble(entry, working = null, error = null) {
  const b = entry.bubble;
  b.innerHTML = entry.text ? `<div class="md">${md(entry.text)}</div>` : "";
  if (working) { const w = document.createElement("div"); w.className = "sub working"; w.textContent = `⚙ ${working}`; b.appendChild(w); }
  if (error) { const e = document.createElement("div"); e.className = "err"; e.textContent = error; b.appendChild(e); }
  if (!entry.text && !working && !error) b.textContent = "…";
  $("log").scrollTop = $("log").scrollHeight;
}
const voice = createVoice({ sendChat, addMsg });
voice.wire();
window.devtoliVoice = voice;

// ---------- the assistant's feed: show and speak everything it says, wherever the request came from ----------
const seenFeed = new Set(), shownRuns = new Set();
let historyUpTo = 0;
function showReply(text, error, status, reportOf) {
  const b = addMsg("bot", "");
  b.innerHTML = text ? `<div class="md">${md(text)}</div>` : `<span class="err">${esc(error || "assistant " + status)}</span>`;
  if (reportOf) { const t = document.createElement("div"); t.className = "sub"; t.textContent = "report from a worker"; b.prepend(t); }
  return b;
}
// The conversation survives a reload: the last exchanges come back from the store before the live feed starts.
async function loadHistory() {
  let h;
  try { h = await api("/api/chat/history?session_id=dashboard&limit=30"); } catch { return; }
  historyUpTo = h.feed_last || 0;
  for (const it of h.items || []) {
    if (it.kind === "exchange") {
      shownRuns.add(it.run_id);
      if (!it.report_of) addMsg("me", String(it.you || "").replace(/^\(voice\) /, ""));
      if (it.status === "running" || it.status === "queued") { const b = addMsg("bot", "…"); b.title = "still working when the page was reloaded"; }
      else showReply(it.reply, it.error, it.status, it.report_of);
    } else if (it.kind === "delegated") addMsg("sys", `→ ${it.worker} is on it: ${it.task}${it.repo ? " (" + short(it.repo) + ")" : ""}`);
    else if (it.kind === "worker_done") addMsg("sys", `${it.worker} finished (${it.status}); the assistant is reporting back`);
  }
  if ((h.items || []).length) addMsg("sys", "— earlier —").classList.add("divider");
}
feed({
  onEvent: (type, ev) => {
    if (seenFeed.has(ev.seq)) return;
    seenFeed.add(ev.seq);
    if (ev.seq <= historyUpTo) return;  // already on screen from the conversation history
    if (type === "delegated") {
      addMsg("sys", `→ ${ev.worker} is on it: ${ev.task}${ev.repo ? " (" + short(ev.repo) + ")" : ""}`);
      world?.say(`${ev.worker}, please take this: ${ev.task}`);
      refreshSoon();
    } else if (type === "worker_done") {
      addMsg("sys", `${ev.worker} finished (${ev.status}); the assistant is reporting back`);
    } else if (type === "assistant_message") {
      const mine = chatRuns.get(ev.run_id);
      if (!mine && !shownRuns.has(ev.run_id)) {  // not sent from this page (voice, devtolictl, a worker report): show it here
        showReply(ev.text, ev.error, ev.status, ev.report_of);
      }
      if (ev.text) { voice.sayAssistant(ev.text); world?.say(ev.text, 15000); }
      refreshSoon();
    }
  },
});
$("chat").addEventListener("submit", (e) => { e.preventDefault(); const t = $("input").value.trim(); if (!t) return; $("input").value = ""; sendChat(t); });
$("chat-new").addEventListener("click", async () => {
  try { await api("/api/chat/reset", { method: "POST", body: JSON.stringify({ session_id: "dashboard" }) }); } catch (e) { toast(e.message, true); return; }
  $("log").querySelectorAll(".msg:not(:first-child)").forEach((m) => m.remove());
  addMsg("sys", "new conversation");
});
$("log").addEventListener("click", (e) => { if (e.target.classList.contains("hint")) sendChat(e.target.textContent); });

// ---------- boot ----------
(async () => {
  try {
    const h = await api("/api/health");
    state.health = h;
    $("mode").textContent = h.demo ? "demo data" : "live";
    $("mode").classList.toggle("demo", h.demo);
    $("runner-state").textContent = h.runner ? "claude ✓" : "claude missing";
    $("runner-state").classList.toggle("off", !h.runner);
    $("runner-state").title = h.runner ? `local runs in ${h.workspace} · up to ${h.max_parallel} in parallel` : "install Claude Code and run `claude login` (or set CLAUDE_CODE_OAUTH_TOKEN) for local runs";
    const sel = $("form-launch").model; if (sel && Array.isArray(h.models)) sel.innerHTML = `<option value="">Claude Code default</option>` + h.models.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
    $("perm-mode").classList.toggle("hidden", !h.permissions || h.permissions === "guarded");
    if (h.permissions && h.permissions !== "guarded") {  // god mode: every run bypasses permission prompts, so the selector would lie
      const perm = $("form-launch").permission_mode; perm.closest("label").classList.add("hidden");
      $("perm-warn").textContent = `Permissions: every run bypasses prompts and repo deny lists (DEVTOLI_AGENT_PERMISSIONS=${h.permissions}); set it to guarded to choose per run.`;
      $("perm-warn").classList.remove("hidden");
    }
    if (!h.chat) addMsg("sys", "Chat is off: the claude CLI was not found in this environment.");
  } catch (e) { toast(`health: ${e.message}`, true); }
  await loadHistory();
  applyHash();
  await loadAll();
  setInterval(() => { if (document.visibilityState === "visible") loadAll(); }, 30000);
})();

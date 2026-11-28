// The World: a 3D office floor for the cockpit.
// Reception at the front: Dev (the assistant) behind the counter, a lounge for idle workers, task desks and a pantry.
// A central aisle leads to one room per onboarded repo, each with a doorway on the aisle side. Every run is a person:
// coding agents walk in through the entrance to their repo's room; workers are briefed at the counter, walk the aisle
// to their room, work at a lit desk, come back to report, then wait in the lounge (and fetch coffee now and then).
// Names, status and each agent's latest line (from /api/runs/live) are DOM labels projected onto the scene, so they
// stay readable at any zoom; hover a person or a bubble to peek at the last lines, click to open the run.
// Low-poly people from primitives; Three.js is vendored.
import * as THREE from "three";
import { OrbitControls } from "./vendor/three/OrbitControls.js";
import { fmtCost, short } from "./api.js";

const SKIN = [0xffdbac, 0xf1c27d, 0xe0ac69, 0xc68642, 0x8d5524, 0x5c3a21];
const HAIR = [0x2b1b0e, 0x101010, 0x6b3e1e, 0xd9b36c, 0x8c8c8c, 0xb5533c, 0x3a2a6b];
const SHIRT = [0x2457c5, 0x0b6e4f, 0xb4540a, 0x6b3fa0, 0xb3261e, 0x1f7a8c, 0xd98e04, 0x444a55];
const PANTS = [0x2c3e50, 0x3b3b3b, 0x5d4037, 0x1f2a44];
const MARK = { done: "✓", failed: "!", blocked: "?", queued: "…", stopped: "■", interrupted: "■" };

// floor plan (world units ≈ metres). The aisle runs along z; the reception is at the front (+z), rooms behind it.
const ROOM_W = 9, ROOM_D = 7, AISLE_W = 4.5, ROW_GAP = 1.2, RECEPTION_D = 8, WALL_H = 1.25, WALL_T = 0.14, WALK = 2.6;
const TAU = Math.PI * 2;
const ACTIVE = (s) => s === "running" || s === "queued";
const angDiff = (from, to) => ((((to - from) % TAU) + TAU + Math.PI) % TAU) - Math.PI;
const young = (run) => { const t = Date.parse(run.started_at || run.created_at || ""); return isNaN(t) || Date.now() - t < 30000; };

function hash(s) { let h = 2166136261; for (const c of String(s)) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); } return h >>> 0; }
const pick = (arr, seed, salt) => arr[(hash(seed + salt)) % arr.length];
const mat = (color, opts = {}) => new THREE.MeshStandardMaterial({ color, roughness: 0.85, ...opts });
const box = (w, h, d, color, opts = {}) => { const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat(color, opts)); m.castShadow = true; m.receiveShadow = true; return m; };
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const V = (x, y, z) => new THREE.Vector3(x, y, z);
const clip = (s, n) => { s = String(s).trim(); if (s.length <= n) return s; const cut = s.slice(0, n - 1), sp = cut.lastIndexOf(" "); return (sp > n / 2 ? cut.slice(0, sp) : cut) + "…"; };

// ---------- people ----------
function makeFigure(seed, fixed = null) {
  const skin = fixed?.skin ?? pick(SKIN, seed, "skin"), hair = fixed?.hair ?? pick(HAIR, seed, "hair"), shirt = fixed?.shirt ?? pick(SHIRT, seed, "shirt"), pants = pick(PANTS, seed, "pants");
  const g = new THREE.Group();
  const limb = (w, h, d, color, x, y, z, sleeve) => {
    const pivot = new THREE.Group(); pivot.position.set(x, y, z);
    const m = box(w, h, d, color); m.position.y = -h / 2; pivot.add(m);
    if (sleeve) { const s = box(w + 0.02, h * 0.45, d + 0.02, sleeve); s.position.y = -h * 0.22; pivot.add(s); }
    g.add(pivot); return pivot;
  };
  const legL = limb(0.17, 0.46, 0.2, pants, -0.12, 0.46, 0), legR = limb(0.17, 0.46, 0.2, pants, 0.12, 0.46, 0);
  const body = box(0.5, 0.56, 0.3, shirt); body.position.y = 0.74; g.add(body);
  const armL = limb(0.14, 0.52, 0.16, skin, -0.33, 0.98, 0, shirt), armR = limb(0.14, 0.52, 0.16, skin, 0.33, 0.98, 0, shirt);
  const head = new THREE.Group(); head.position.y = 1.02;
  const face = box(0.38, 0.38, 0.36, skin); face.position.y = 0.19; head.add(face);
  const hairM = box(0.4, 0.14, 0.38, hair); hairM.position.y = 0.36; head.add(hairM);
  const back = box(0.4, 0.26, 0.1, hair); back.position.set(0, 0.22, -0.15); head.add(back);
  for (const sx of [-0.09, 0.09]) { const eye = box(0.05, 0.06, 0.02, 0x1a1a1a, { roughness: 0.3 }); eye.position.set(sx, 0.22, 0.19); head.add(eye); }
  g.add(head);
  g.userData.parts = { legL, legR, armL, armR, head, body };
  g.traverse((o) => { if (o.isMesh) o.userData.figure = g; });
  return g;
}

// ---------- furniture ----------
function plant() {
  const g = new THREE.Group();
  const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.18, 0.14, 0.3, 10), mat(0x8d5a3b)); pot.position.y = 0.15; pot.castShadow = true; g.add(pot);
  for (let i = 0; i < 3; i++) { const leaf = new THREE.Mesh(new THREE.SphereGeometry(0.22 - i * 0.04, 8, 6), mat(0x3a8f4a)); leaf.position.set((i - 1) * 0.12, 0.45 + i * 0.12, (i % 2) * 0.1); leaf.castShadow = true; g.add(leaf); }
  return g;
}
// A desk faces +z: screen at the back (-z), chair in front (+z); the person sits at z + 0.62 looking at the screen.
function makeDesk() {
  const d = new THREE.Group();
  const top = box(1.2, 0.05, 0.6, 0xd9cdb8); top.position.y = 0.73; d.add(top);
  for (const [x, z] of [[-0.55, -0.25], [0.55, -0.25], [-0.55, 0.25], [0.55, 0.25]]) { const l = box(0.04, 0.72, 0.04, 0x6d6d6d); l.position.set(x, 0.36, z); d.add(l); }
  const stand = box(0.08, 0.16, 0.08, 0x2a2d33); stand.position.set(0, 0.83, -0.15); d.add(stand);
  const screen = box(0.5, 0.32, 0.03, 0x1e2126, { emissive: 0x0b2f3a, emissiveIntensity: 0.2 }); screen.position.set(0, 1.0, -0.17); screen.rotation.x = -0.12; d.add(screen);
  const kb = box(0.36, 0.02, 0.12, 0x3a3f47); kb.position.set(0, 0.77, 0.1); d.add(kb);
  const seat = box(0.44, 0.06, 0.44, 0x2f3a4a); seat.position.set(0, 0.44, 0.62); d.add(seat);
  const back = box(0.44, 0.48, 0.06, 0x2f3a4a); back.position.set(0, 0.7, 0.83); d.add(back);
  const post = box(0.05, 0.4, 0.05, 0x6d6d6d); post.position.set(0, 0.2, 0.62); d.add(post);
  d.userData.screen = screen;
  return d;
}
function sofa(color = 0x4a5d73) {
  const g = new THREE.Group();
  const seat = box(2.0, 0.42, 0.8, color); seat.position.y = 0.21; g.add(seat);
  const back = box(2.0, 0.5, 0.2, color); back.position.set(0, 0.66, -0.3); g.add(back);
  for (const sx of [-0.95, 0.95]) { const arm = box(0.12, 0.6, 0.8, color); arm.position.set(sx, 0.3, 0); g.add(arm); }
  return g;
}
function waterCooler() {
  const g = new THREE.Group();
  const body = new THREE.Mesh(new THREE.CylinderGeometry(0.17, 0.19, 1.0, 12), mat(0xd8dde3)); body.position.y = 0.5; body.castShadow = true; g.add(body);
  const bottle = new THREE.Mesh(new THREE.CylinderGeometry(0.15, 0.17, 0.5, 12), mat(0x7fb6e6, { transparent: true, opacity: 0.7, roughness: 0.2 })); bottle.position.y = 1.25; g.add(bottle);
  const cap = new THREE.Mesh(new THREE.SphereGeometry(0.15, 10, 8), mat(0x7fb6e6, { transparent: true, opacity: 0.7, roughness: 0.2 })); cap.position.y = 1.5; g.add(cap);
  return g;
}
function coffeeMachine() {
  const g = new THREE.Group();
  const body = box(0.42, 0.5, 0.4, 0x2a2d33, { roughness: 0.5 }); body.position.y = 0.25; g.add(body);
  const light = box(0.06, 0.06, 0.02, 0xff5a3c, { emissive: 0xff5a3c, emissiveIntensity: 1.5 }); light.position.set(0.12, 0.38, 0.21); g.add(light);
  const cup = new THREE.Mesh(new THREE.CylinderGeometry(0.05, 0.04, 0.1, 10), mat(0xffffff)); cup.position.set(-0.08, 0.05, 0.28); g.add(cup);
  return g;
}
// Flat textured sign (used once, on the front of the reception counter).
function textPlane(text, { w = 2.6, h = 0.44, size = 96, color = "#0b6e4f", bg = "#efe9dd" } = {}) {
  const c = document.createElement("canvas"); c.width = 1024; c.height = Math.round(1024 * h / w);
  const ctx = c.getContext("2d"); ctx.fillStyle = bg; ctx.fillRect(0, 0, c.width, c.height);
  ctx.fillStyle = color; ctx.font = `600 ${size}px IBM Plex Sans, system-ui, sans-serif`; ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillText(text, c.width / 2, c.height / 2 + 4);
  const tex = new THREE.CanvasTexture(c); tex.colorSpace = THREE.SRGBColorSpace; tex.anisotropy = 4;
  return new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({ map: tex }));
}

// ---------- the world ----------
export function createWorld(container, { onSelect } = {}) {
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(dark ? 0x15171c : 0xe9e6df);
  const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 300);
  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "low-power" });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.toneMapping = THREE.ACESFilmicToneMapping; renderer.toneMappingExposure = dark ? 1.05 : 1.0;
  container.appendChild(renderer.domElement);
  const overlay = document.createElement("div"); overlay.className = "world-overlay"; container.appendChild(overlay);
  const tip = container.querySelector(".world-tip");
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true; controls.maxPolarAngle = Math.PI / 2.2; controls.minDistance = 6; controls.maxDistance = 90;

  scene.add(new THREE.HemisphereLight(dark ? 0xb8c4dd : 0xffffff, dark ? 0x3a3a38 : 0x9a917f, dark ? 1.6 : 1.0));
  const sun = new THREE.DirectionalLight(0xfff4e0, dark ? 1.8 : 2.2); sun.position.set(16, 26, 12); sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048); sun.shadow.bias = -0.0005;
  Object.assign(sun.shadow.camera, { left: -40, right: 40, top: 40, bottom: -40, near: 1, far: 90 }); scene.add(sun);
  const fill = new THREE.DirectionalLight(dark ? 0x7fa4ff : 0xdfe8ff, dark ? 0.7 : 0.4); fill.position.set(-18, 10, -14); scene.add(fill);

  const building = new THREE.Group(); scene.add(building);
  const rooms = new Map();      // repo -> { group, floor, desks[], door, anchor, side, label, deskI }
  const figures = new Map();    // key (run id, or "w:<name>" for workers) -> figure record
  const runIndex = new Map();   // run id -> figure record
  const labels = new Set();     // DOM labels projected onto the scene
  const clock = new THREE.Clock();
  let active = false, raf = 0, hovered = null, planKey = "", floor = null, aisle = null, outerWalls = [], RZ = 0;
  const carpet = dark ? 0x2a2e36 : 0xcfc8ba, carpetRoom = dark ? 0x303640 : 0xd9d2c4, wallC = dark ? 0x5a616c : 0xe3ded3, trimC = dark ? 0x7c8594 : 0xbfb8aa;
  const ray = new THREE.Raycaster(), mouse = new THREE.Vector2(-2, -2);

  // ---------- DOM labels ----------
  function addLabel(cls, html, getPos) {
    const el = document.createElement("div"); el.className = cls; el.innerHTML = html; overlay.appendChild(el);
    const L = { el, getPos, hidden: false }; labels.add(L); return L;
  }
  function removeLabel(L) { if (!L) return; L.el.remove(); labels.delete(L); }
  const _v = new THREE.Vector3();
  function placeLabels() {
    const w = renderer.domElement.clientWidth, h = renderer.domElement.clientHeight;
    for (const L of labels) {
      L.getPos(_v).project(camera);
      const off = _v.z > 1 || _v.z < -1 || Math.abs(_v.x) > 1.6 || Math.abs(_v.y) > 1.6;
      if (off !== L.hidden) { L.hidden = off; L.el.style.visibility = off ? "hidden" : ""; }
      if (off) continue;
      L.el.style.setProperty("--x", (((_v.x + 1) / 2) * w).toFixed(1) + "px");
      L.el.style.setProperty("--y", (((1 - _v.y) / 2) * h).toFixed(1) + "px");
      L.el.style.zIndex = String(Math.round((1 - _v.z) * 5000));
    }
  }
  const placeTip = (clientX, clientY) => { if (!tip) return; const r = container.getBoundingClientRect(); tip.style.left = `${Math.min(clientX - r.left + 14, r.width - 310)}px`; tip.style.top = `${Math.max(4, clientY - r.top - 10)}px`; };
  function showTip(f, e) { if (!tip) return; tip.innerHTML = tipHtml(f); tip.classList.remove("hidden"); if (e) placeTip(e.clientX, e.clientY); }
  function hideTip() { tip?.classList.add("hidden"); }
  function tipHtml(f) {
    if (f.assistant) return `<b>Dev · the front desk</b><br>${A.active ? A.active + " conversation(s) in progress" : "idle, listening"}${A.text ? "<pre>" + esc(A.text) + "</pre>" : ""}`;
    const r = f.run;
    return `<b>${esc(r.agent_name ? r.agent_name + " · " : "")}${esc(r.title || r.id)}</b><br>${esc(short(r.repo))} · ${esc(r.status)}${r.cost_usd ? " · " + fmtCost(r.cost_usd) : ""}${f.lines?.length ? "<pre>" + esc(f.lines.slice(-6).join("\n")) + "</pre>" : ""}<div class="sub">click to open the run</div>`;
  }
  // A speech bubble: name chip (status dot, name, repo, mark) and up to two lines of text, anchored above the head.
  function makeBubble(holder, getPos, assistant = false) {
    const L = addLabel("wb wb-empty" + (assistant ? " wb-assistant" : ""), `<div class="wb-head"><i class="wb-dot"></i><b class="wb-name"></b><span class="wb-repo"></span><span class="wb-mark"></span></div><div class="wb-text"></div>`, getPos);
    L.el.addEventListener("pointerenter", (e) => showTip(holder, e));
    L.el.addEventListener("pointermove", (e) => placeTip(e.clientX, e.clientY));
    L.el.addEventListener("pointerleave", hideTip);
    L.el.addEventListener("click", (e) => { e.stopPropagation(); if (!holder.assistant) onSelect?.(holder.run.id); });
    holder.bubble = L; holder.text = "";
    return L;
  }
  function refreshBubble(f) {
    const el = f.bubble.el, r = f.run, st = f.assistant ? (A.active ? "running" : "idle") : (f.phase === "lounge" ? "idle" : r.status);
    el.className = `wb wb-${st}${f.text ? "" : " wb-empty"}${f.assistant ? " wb-assistant" : ""}`;
    el.querySelector(".wb-name").textContent = f.assistant ? "Dev" : (r.agent_name || (r.kind === "onboard" ? "Onboarding" : clip(r.title || "Agent", 26)));
    el.querySelector(".wb-repo").textContent = f.assistant ? "front desk" : short(r.repo);
    el.querySelector(".wb-mark").textContent = f.assistant ? "" : (f.phase === "lounge" ? "" : MARK[r.status] || "");
    el.querySelector(".wb-text").textContent = f.text;
  }
  function setBubble(f, text) { text = (text || "").trim(); if (f.text === text) return; f.text = text; refreshBubble(f); }

  // ---------- reception (built once; placed by layout) ----------
  const recep = new THREE.Group(); building.add(recep);
  const counter = box(3.6, 1.0, 0.7, 0x6b4f3a); counter.position.set(0, 0.5, 0); recep.add(counter);
  const counterTop = box(3.8, 0.08, 0.95, 0x8f6b4a); counterTop.position.set(0, 1.04, 0); recep.add(counterTop);
  const wordmark = textPlane("devtoli · Front desk"); wordmark.position.set(0, 0.55, 0.356); recep.add(wordmark);
  const monitor = box(0.46, 0.3, 0.03, 0x1e2126, { emissive: 0x0b2f3a, emissiveIntensity: 0.3 }); monitor.position.set(-0.9, 1.25, -0.15); monitor.rotation.x = -0.15; recep.add(monitor);
  const bell = new THREE.Mesh(new THREE.SphereGeometry(0.08, 10, 8), mat(0xd4af37, { metalness: 0.6, roughness: 0.3 })); bell.position.set(1.1, 1.16, 0.15); recep.add(bell);
  const backPanel = box(5.2, 2.2, 0.16, dark ? 0x3b4556 : 0xcdd6e3); backPanel.position.set(0, 1.1, -2.2); recep.add(backPanel);
  const logoMark = box(0.5, 0.5, 0.04, 0x0b6e4f, { emissive: 0x0b6e4f, emissiveIntensity: dark ? 0.4 : 0.1 }); logoMark.position.set(0, 1.5, -2.1); recep.add(logoMark);
  // lounge (left): two sofas facing the entrance, a table and a rug in front of them
  const sofaA = sofa(); sofaA.position.set(-9.0, 0, -1.7); recep.add(sofaA);
  const sofaB = sofa(0x5d4a73); sofaB.position.set(-6.4, 0, -1.7); recep.add(sofaB);
  const table = box(1.1, 0.4, 0.7, 0x8f6b4a); table.position.set(-7.7, 0.2, 0.7); recep.add(table);
  const rug = new THREE.Mesh(new THREE.CircleGeometry(2.4, 28), mat(dark ? 0x3b3f52 : 0xb9c3d9)); rug.rotation.x = -Math.PI / 2; rug.position.set(-7.7, 0.012, 0.2); rug.receiveShadow = true; recep.add(rug);
  // task desks (right): open desks for workers whose job has no repo; they face the entrance
  const poolDesks = [];
  for (let i = 0; i < 3; i++) { const d = makeDesk(); d.position.set(4.4 + i * 2.0, 0, -0.8); d.rotation.y = Math.PI; recep.add(d); poolDesks.push(d); }
  // pantry (far right)
  const pantry = box(2.4, 1.0, 0.6, 0x6b4f3a); pantry.position.set(10.3, 0.5, -2.5); recep.add(pantry);
  const pantryTop = box(2.5, 0.06, 0.7, 0xd9cdb8); pantryTop.position.set(10.3, 1.03, -2.5); recep.add(pantryTop);
  const machine = coffeeMachine(); machine.position.set(9.7, 1.06, -2.5); recep.add(machine);
  const cooler = waterCooler(); cooler.position.set(11.6, 0, -2.1); recep.add(cooler);
  for (const [x, z] of [[-4.2, -2.0], [4.2, -2.0], [-2.9, 3.3], [2.9, 3.3]]) { const p = plant(); p.position.set(x, 0.02, z); recep.add(p); }
  const mat_ = new THREE.Mesh(new THREE.PlaneGeometry(3.6, 1.2), mat(dark ? 0x23262c : 0x8f8777)); mat_.rotation.x = -Math.PI / 2; mat_.position.set(0, 0.012, 3.9); mat_.receiveShadow = true; recep.add(mat_);
  const assistant = makeFigure("assistant", { skin: 0xe0ac69, hair: 0x2b1b0e, shirt: 0x0b6e4f });
  scene.add(assistant);
  const A = { assistant: true, active: 0, bubble: null, text: "", say: "", sayUntil: 0, run: {} };
  makeBubble(A, (out) => out.set(assistant.position.x, assistant.position.y + 1.78, assistant.position.z), true);
  refreshBubble(A);
  addLabel("wl wl-soft", "Front desk", (o) => o.set(-2.2, 1.2, RZ - 0.5));
  addLabel("wl wl-soft", "Lounge", (o) => o.set(-7.4, 0.05, RZ + 3.5));
  addLabel("wl wl-soft", "Task desks", (o) => o.set(6.4, 0.05, RZ + 0.4));
  addLabel("wl wl-soft", "Pantry", (o) => o.set(10.3, 0.05, RZ - 1.1));

  // spots in the reception (absolute; RZ is the reception centre, set by layout)
  const S = {
    brief: () => V(1.7, 0, RZ + 1.4), report: () => V(-1.7, 0, RZ + 1.4), entrance: () => V(0, 0, RZ + 3.5), dev: () => V(0, 0, RZ - 1.1),
    aisleIn: () => V(0, 0, RZ - 4.8), passage: (s) => [V(s * 3.0, 0, RZ + 0.6), V(s * 3.0, 0, RZ - 3.6)], walkway: (x) => V(x, 0, RZ + 2.1),
    pool: (i) => ({ pos: V(4.4 + (i % 3) * 2.0, 0, RZ - 1.92), via: [V(3.4 + (i % 3) * 2.0, 0, RZ + 0.2), V(3.4 + (i % 3) * 2.0, 0, RZ - 1.92)], face: 0, desk: poolDesks[i % 3] }),
    poolWait: (i) => ({ pos: V(3.6 + (i % 4) * 0.8, 0, RZ + 0.3), face: 0 }),
    pantry: (i) => ({ pos: V(9.8 + (i % 2) * 0.9, 0, RZ - 2.1), face: Math.PI }),
  };
  const SEATS = [
    { x: -9.6, z: -2.2, face: 0, sit: true }, { x: -8.4, z: -2.2, face: 0, sit: true }, { x: -7.0, z: -2.2, face: 0, sit: true }, { x: -5.8, z: -2.2, face: 0, sit: true },
    { x: -10.6, z: 0.4, face: Math.PI / 2, sit: false }, { x: -9.4, z: 2.3, face: Math.PI * 0.75, sit: false }, { x: -7.6, z: 2.9, face: Math.PI, sit: false },
  ];
  const seatTaken = new Array(SEATS.length).fill(null);
  const seatTarget = (i) => { const s = SEATS[i]; return { pos: V(s.x, 0, RZ + s.z), via: s.sit ? [V(s.x, 0, RZ - 1.3)] : [], face: s.face }; };
  function takeSeat(f) { if (f.seat >= 0) return f.seat; let i = seatTaken.indexOf(null); if (i < 0) i = hash(f.key) % SEATS.length; seatTaken[i] = f; f.seat = i; return i; }
  function freeSeat(f) { if (f.seat >= 0 && seatTaken[f.seat] === f) seatTaken[f.seat] = null; f.seat = -1; }

  // ---------- rooms ----------
  function layout(repoNames, repos) {
    const key = repoNames.join("|");
    if (key === planKey) return;
    planKey = key;
    for (const [repo, r] of rooms) if (!repoNames.includes(repo)) { building.remove(r.group); removeLabel(r.label); rooms.delete(repo); }
    const rowsN = Math.max(1, Math.ceil(repoNames.length / 2));
    const depth = RECEPTION_D + rowsN * (ROOM_D + ROW_GAP) + 2, width = ROOM_W * 2 + AISLE_W + 2;
    RZ = depth / 2 - RECEPTION_D / 2;
    recep.position.set(0, 0, RZ - 0.5); assistant.position.copy(S.dev());
    if (floor) building.remove(floor); if (aisle) building.remove(aisle);
    for (const w of outerWalls) building.remove(w); outerWalls = [];
    floor = new THREE.Mesh(new THREE.BoxGeometry(width, 0.16, depth), mat(carpet)); floor.position.y = -0.08; floor.receiveShadow = true; building.add(floor);
    aisle = new THREE.Mesh(new THREE.BoxGeometry(AISLE_W, 0.02, depth - RECEPTION_D), mat(dark ? 0x3a3f4a : 0xbdb6a7)); aisle.position.set(0, 0.01, -RECEPTION_D / 2); aisle.receiveShadow = true; building.add(aisle);
    const half = width / 2, back = -depth / 2, front = depth / 2, doorHalf = 2.6;
    const walls = [
      [0, back, width, WALL_T], [-half, 0, WALL_T, depth], [half, 0, WALL_T, depth],
      [-(half + doorHalf) / 2, front, half - doorHalf, WALL_T], [(half + doorHalf) / 2, front, half - doorHalf, WALL_T],
    ];
    for (const [x, z, w, d] of walls) { const m = box(w, WALL_H, d, wallC); m.position.set(x, WALL_H / 2, z); building.add(m); outerWalls.push(m); }
    repoNames.forEach((repo, idx) => {
      const side = idx % 2 === 0 ? -1 : 1, row = Math.floor(idx / 2);
      const cx = side * (AISLE_W / 2 + ROOM_W / 2), cz = RZ - RECEPTION_D / 2 - 1 - ROW_GAP - ROOM_D / 2 - row * (ROOM_D + ROW_GAP);
      let r = rooms.get(repo);
      if (!r) {
        const group = new THREE.Group();
        const fl = new THREE.Mesh(new THREE.BoxGeometry(ROOM_W - 0.2, 0.03, ROOM_D - 0.2), mat(carpetRoom)); fl.position.y = 0.015; fl.receiveShadow = true; group.add(fl);
        const spec = [
          [side * (ROOM_W / 2), 0, WALL_T, ROOM_D],                                   // outer side
          [0, -ROOM_D / 2, ROOM_W, WALL_T],                                           // back
          [0, ROOM_D / 2, ROOM_W, WALL_T],                                            // front
          [-side * (ROOM_W / 2), -ROOM_D / 4 - 0.6, WALL_T, ROOM_D / 2 - 1.2],        // aisle side, behind the door
          [-side * (ROOM_W / 2), ROOM_D / 4 + 0.6, WALL_T, ROOM_D / 2 - 1.2],         // aisle side, in front of the door
        ];
        for (const [x, z, w, d] of spec) { const m = box(w, WALL_H, d, wallC); m.position.set(x, WALL_H / 2, z); group.add(m); }
        const lintel = box(WALL_T + 0.04, 0.08, 2.5, trimC); lintel.position.set(-side * (ROOM_W / 2), WALL_H + 0.02, 0); group.add(lintel);
        const board = box(2.4, 1.0, 0.04, 0xf7f7f3); board.position.set(side * 1.2, 0.85, -ROOM_D / 2 + 0.1); group.add(board);
        const m1 = box(1.6, 0.05, 0.02, 0x2457c5); m1.position.set(side * 1.0, 0.98, -ROOM_D / 2 + 0.13); group.add(m1);
        const m2 = box(1.1, 0.05, 0.02, 0xb3261e); m2.position.set(side * 1.3, 0.82, -ROOM_D / 2 + 0.13); group.add(m2);
        const pl = plant(); pl.position.set(-side * 3.6, 0.02, -2.8); group.add(pl);
        building.add(group);
        r = { group, floor: fl, desks: [], door: new THREE.Vector3(), anchor: new THREE.Vector3(), side, deskI: 0, waitI: 0, label: null };
        r.label = addLabel("wl", `<i class="wl-dot"></i><b>${esc(short(repo))}</b><span class="wl-n"></span>`, (o) => o.set(r.door.x, WALL_H + 1.05, r.door.z));
        rooms.set(repo, r);
      }
      r.group.position.set(cx, 0, cz); r.anchor.set(cx, 0, cz); r.door.set(side * (AISLE_W / 2), 0, cz);
      const score = repos.find((x) => x.full_name === repo)?.health?.score;
      r.floor.material.color.set(score === "green" ? (dark ? 0x2f4a41 : 0xcfe6da) : score === "amber" ? (dark ? 0x4d4330 : 0xf0e2c0) : carpetRoom);
      r.label.el.querySelector(".wl-dot").className = "wl-dot " + (score || "");
    });
    frame();
  }
  function ensureDesks(r, n) {
    while (r.desks.length < Math.min(4, n)) {
      const i = r.desks.length, col = i % 2, row = Math.floor(i / 2);
      const d = makeDesk(); d.position.set(r.side * (1.0 + col * 2.4), 0, -ROOM_D / 2 + 1.3 + row * 2.6);
      r.group.add(d); r.desks.push(d);
    }
  }
  const inside = (r) => V(r.door.x + r.side * 1.2, 0, r.door.z);
  const doorway = (r) => V(r.door.x, 0, r.door.z);
  function deskTarget(r) {
    const d = r.desks[r.deskI++ % r.desks.length];
    const chair = r.anchor.clone().add(d.position).add(V(0, 0, 0.62)), walk = chair.z + 0.83;
    return { pos: chair, via: [V(inside(r).x, 0, walk), V(chair.x, 0, walk)], face: Math.PI, room: r, desk: d };
  }
  const waitTarget = (r, i) => ({ pos: r.anchor.clone().add(V(r.side * (3.4 - Math.floor(i / 2) * 0.9), 0, 2.6 - (i % 2) * 0.7)), face: -r.side * Math.PI / 2, room: r });
  const chatTarget = (r, i) => ({ pos: r.anchor.clone().add(V(r.side * (0.8 + i * 1.1), 0, 2.7)), face: (i % 2 === 0 ? 1 : -1) * Math.PI / 2 * r.side, room: r });
  const crateTarget = (r) => ({ pos: r.anchor.clone().add(V(-r.side * 2.0, 0, 2.4)), face: 0, room: r });
  function roomAt(p) { for (const r of rooms.values()) if (Math.abs(p.x - r.anchor.x) <= ROOM_W / 2 + 0.2 && Math.abs(p.z - r.anchor.z) <= ROOM_D / 2 + 0.2) return r; return null; }
  const inFront = (p) => p.z > RZ - 4.2;

  // Walk like a person: through doors, along the aisle, around the reception counter.
  function routeTo(from, t) {
    const path = [], cur = roomAt(from), dst = t.room || roomAt(t.pos);
    const fromFront = inFront(from), toFront = !dst && inFront(t.pos);
    if (cur && cur !== dst) { path.push(inside(cur), doorway(cur), V(0, 0, cur.door.z)); }
    if (fromFront && !toFront) { const s = dst ? dst.side : (Math.sign(from.x) || 1); path.push(...S.passage(s), S.aisleIn()); }
    if (dst && dst !== cur) { path.push(V(0, 0, dst.door.z), doorway(dst), inside(dst)); }
    if (!fromFront && toFront) { const s = cur ? cur.side : (Math.sign(from.x) || 1); path.push(S.aisleIn(), ...S.passage(s).reverse()); }
    for (const v of t.via || []) path.push(v);
    path.push(t.pos.clone());
    return path;
  }
  function goto(f, t) {
    f.desk = t.desk || null; f.faceTo = t.face ?? f.faceTo;
    if (t.immediate) { f.group.position.copy(t.pos); f.group.rotation.y = f.faceTo; f.path = []; f.target.copy(t.pos); return; }
    if (f.target.equals(t.pos)) return;
    f.target.copy(t.pos); f.path = routeTo(f.group.position, t);
  }
  const lastLine = (f) => (f.lines?.length ? f.lines[f.lines.length - 1] : "");

  // ---------- figures ----------
  function ensure(key, run, kind) {
    let f = figures.get(key);
    if (!f) {
      const group = makeFigure(kind === "worker" ? key : run.id);
      const e = S.entrance(); e.x += ((hash(key) % 5) - 2) * 0.45;  // people entering don't stack on one spot
      group.position.copy(kind === "worker" ? S.brief() : e);
      scene.add(group);
      f = { key, group, run, kind, phase: "new", target: V(1e9, 0, 1e9), path: [], desk: null, faceTo: 0, lines: [], seed: hash(key) % 7, crate: null, bubble: null, text: "",
            briefUntil: 0, reportUntil: 0, seat: -1, wander: "seat", wanderAt: 0, work: null };
      if (kind === "onboard") { f.crate = box(0.42, 0.34, 0.34, 0xc9a66b); f.crate.position.set(0, 0.95, 0.35); group.add(f.crate); }
      makeBubble(f, (out) => out.set(group.position.x, group.position.y + 1.78, group.position.z));
      figures.set(key, f);
    }
    return f;
  }
  function remove(f) { scene.remove(f.group); removeLabel(f.bubble); freeSeat(f); figures.delete(f.key); }
  function toLounge(f, immediate = false) {
    f.phase = "lounge"; f.wander = "seat"; f.wanderAt = performance.now() + 15000 + Math.random() * 20000; f.desk = null;
    goto(f, { ...seatTarget(takeSeat(f)), immediate }); setBubble(f, ""); refreshBubble(f);
  }
  function finishWorker(f) {
    if (f.phase === "report" || f.phase === "lounge") return;
    f.phase = "report"; f.reportUntil = 0; f.desk = null;
    goto(f, { pos: S.report(), face: 0 });
    setBubble(f, lastLine(f) || (f.run.status === "done" ? "Done, here is my report." : `Stopped: ${f.run.status}.`)); refreshBubble(f);
  }
  function applyWorker(f, run, work) {
    const sameJob = f.run.id === run.id;
    f.run = run;
    if (ACTIVE(run.status)) {
      f.work = work;
      if (!sameJob || f.phase === "new" || f.phase === "lounge" || f.phase === "report") {
        freeSeat(f);
        if (f.phase === "new" && !young(run)) { f.phase = "work"; goto(f, { ...work, immediate: true }); }
        else { const fresh = f.phase === "new"; f.phase = "brief"; f.briefUntil = 0; goto(f, { pos: S.brief(), face: 0, immediate: fresh }); setBubble(f, "Got it, on my way."); }
      } else if (f.phase === "work") goto(f, work);
    } else if (f.phase === "new") toLounge(f, true);
    else if (f.phase === "work" || f.phase === "brief") finishWorker(f);
    refreshBubble(f);
  }

  // ---------- data in ----------
  function update(state) {
    const runs = state.runs || [], repos = state.repos || [];
    const byRepo = new Map(), workers = new Map();
    for (const r of runs) {
      if (r.kind === "chat") continue;
      if (r.kind === "worker") { const k = "w:" + (r.agent_name || r.id), cur = workers.get(k); if (!cur || (ACTIVE(r.status) && !ACTIVE(cur.status))) workers.set(k, r); continue; }
      if (!byRepo.has(r.repo)) byRepo.set(r.repo, []); byRepo.get(r.repo).push(r);
    }
    const shown = repos.filter((r) => r.onboarded || byRepo.has(r.full_name)).map((r) => r.full_name);
    for (const k of byRepo.keys()) if (!shown.includes(k)) shown.push(k);
    for (const w of workers.values()) if (ACTIVE(w.status) && w.repo && !shown.includes(w.repo)) shown.push(w.repo);
    layout(shown.filter((n) => n && n !== "cockpit/assistant"), repos);
    const keep = new Set();
    const workersIn = (repo) => [...workers.values()].filter((w) => w.status === "running" && w.repo === repo).length;
    for (const [repo, r] of rooms) {
      const list = byRepo.get(repo) || [];
      const act = list.filter((x) => ACTIVE(x.status)), done = list.filter((x) => !ACTIVE(x.status) && x.kind === "agent").slice(0, 3);
      ensureDesks(r, Math.max(2, act.filter((x) => x.kind !== "onboard" && x.status === "running").length + workersIn(repo)));
      r.deskI = 0; r.waitI = 0;
      let chatI = 0;
      for (const run of act.concat(done)) {
        const f = ensure(run.id, run, run.kind); keep.add(run.id); f.run = { ...f.run, ...run };
        const t = run.kind === "onboard" ? crateTarget(r) : run.status === "running" ? deskTarget(r) : run.status === "queued" ? waitTarget(r, r.waitI++) : chatTarget(r, chatI++);
        if (f.phase === "new") { f.phase = "work"; goto(f, { ...t, immediate: !young(run) }); } else goto(f, t);
        refreshBubble(f);
      }
    }
    let poolI = 0, poolW = 0;
    for (const [key, run] of workers) {
      const f = ensure(key, run, "worker"); keep.add(key);
      const r = rooms.get(run.repo) || null;
      const work = !ACTIVE(run.status) ? null : run.status === "running" ? (r ? deskTarget(r) : S.pool(poolI++)) : (r ? waitTarget(r, r.waitI++) : S.poolWait(poolW++));
      applyWorker(f, { ...f.run, ...run }, work);
    }
    for (const f of [...figures.values()]) if (!keep.has(f.key)) remove(f);
    runIndex.clear(); for (const f of figures.values()) runIndex.set(f.run.id, f);
    for (const r of rooms.values()) for (const d of r.desks) d.userData.screen.material.emissiveIntensity = 0.15;
    for (const d of poolDesks) d.userData.screen.material.emissiveIntensity = 0.15;
    for (const r of rooms.values()) { const n = [...figures.values()].filter((f) => f.phase === "work" && f.run.status === "running" && f.run.repo === r.anchor && false).length; r.label.el.querySelector(".wl-n").textContent = countWorking(r); }
    A.active = runs.filter((x) => x.kind === "chat" && ACTIVE(x.status)).length;
    refreshBubble(A);
  }
  function countWorking(r) {
    let n = 0; for (const f of figures.values()) if (f.phase === "work" && ACTIVE(f.run.status) && rooms.get(f.run.repo) === r) n++;
    return n ? `${n} working` : "quiet";
  }
  function live(items) {
    let latestChat = null;
    for (const it of items || []) {
      if (it.kind === "chat") { if (!latestChat || it.status === "running") latestChat = it; continue; }
      const f = runIndex.get(it.id);
      if (!f || f.run.id !== it.id) continue;
      f.lines = it.lines || [];
      const was = f.run.status;
      if (was !== it.status) {
        f.run = { ...f.run, status: it.status };
        if (f.kind === "worker" && ACTIVE(was) && !ACTIVE(it.status)) finishWorker(f);
      }
      if (ACTIVE(it.status) && f.phase !== "brief") setBubble(f, it.last);
      refreshBubble(f);
    }
    A.active = (items || []).filter((r) => r.kind === "chat" && ACTIVE(r.status)).length;
    if (latestChat && !A.say) setBubble(A, latestChat.last);
    refreshBubble(A);
  }
  function say(text, ms = 12000) { A.say = text; A.sayUntil = performance.now() + ms; setBubble(A, text); }

  // Look at the whole floor from the visitor's side (front-right, elevated), as close as fits the viewport.
  const VIEW_DIR = new THREE.Vector3(0.5, 0.74, 1.0).normalize();
  function frame() {
    if (!floor) return;
    const b = new THREE.Box3().setFromObject(floor), c = b.getCenter(new THREE.Vector3());
    const corners = [];
    for (const x of [b.min.x, b.max.x]) for (const z of [b.min.z, b.max.z]) for (const y of [0, 2.8]) corners.push(V(x, y, z));
    controls.target.set(c.x, 0.4, c.z + 0.5);
    const fits = (d) => {
      camera.position.copy(controls.target).addScaledVector(VIEW_DIR, d); camera.lookAt(controls.target); camera.updateMatrixWorld();
      return corners.every((p) => { const q = p.clone().project(camera); return Math.abs(q.x) <= 0.95 && Math.abs(q.y) <= 0.95; });
    };
    let lo = 8, hi = 160;
    for (let i = 0; i < 20; i++) { const mid = (lo + hi) / 2; if (fits(mid)) hi = mid; else lo = mid; }
    camera.position.copy(controls.target).addScaledVector(VIEW_DIR, hi);
    controls.update();
  }

  // ---------- animation ----------
  function pose(p, f, t, seated, talking) {
    const st = f.phase === "lounge" ? "idle" : f.run.status, s = f.seed;
    p.legL.rotation.x = p.legR.rotation.x = 0; p.head.rotation.set(0, 0, 0); p.armR.rotation.z = 0; p.armL.rotation.x = p.armR.rotation.x = 0;
    if (f.crate) { p.armL.rotation.x = p.armR.rotation.x = -1.3; p.head.rotation.y = Math.sin(t * 2) * 0.3; return 0; }
    if (talking) { p.armR.rotation.x = -0.8 + Math.sin(t * 5 + s) * 0.25; p.armL.rotation.x = Math.sin(t * 1.3) * 0.05; p.head.rotation.x = 0.05; return 0; }
    if (seated) p.legL.rotation.x = p.legR.rotation.x = -1.4;
    if (st === "running") { p.armL.rotation.x = -1.1 + Math.sin(t * 14 + s) * 0.12; p.armR.rotation.x = -1.1 + Math.cos(t * 13 + s) * 0.12; p.head.rotation.x = 0.15 + Math.sin(t * 1.5) * 0.04; }
    else if (st === "failed") { p.head.rotation.x = 0.5; p.armL.rotation.x = p.armR.rotation.x = 0.1; }
    else if (st === "blocked") { p.armR.rotation.x = Math.PI - 0.6; p.armR.rotation.z = -0.4; p.head.rotation.z = 0.2 + Math.sin(t * 3) * 0.05; }
    else { p.armL.rotation.x = Math.sin(t * 1.3 + s) * 0.06; p.armR.rotation.x = -Math.sin(t * 1.3 + s) * 0.06; p.head.rotation.y = Math.sin(t * 0.6 + s) * 0.35; }
    return seated ? -0.1 : 0;
  }
  function tick(f, now) {
    if (f.path.length) return;
    if (f.phase === "brief") {
      if (!f.briefUntil) f.briefUntil = now + 3500;
      else if (now > f.briefUntil) { f.phase = "work"; f.briefUntil = 0; setBubble(f, ""); if (f.work) goto(f, f.work); refreshBubble(f); }
    } else if (f.phase === "report") {
      if (!f.reportUntil) f.reportUntil = now + 8000;
      else if (now > f.reportUntil) toLounge(f);
    } else if (f.phase === "lounge") {
      if (f.wander === "seat" && now > f.wanderAt) { f.wander = "toPantry"; const s = SEATS[f.seat] || SEATS[0]; goto(f, { ...S.pantry(f.seat), via: [V(s.x, 0, RZ - 1.0), S.walkway(-4.5), S.walkway(9.2)] }); }
      else if (f.wander === "toPantry") { f.wander = "pantry"; f.wanderAt = now + 4000 + Math.random() * 3000; }
      else if (f.wander === "pantry" && now > f.wanderAt) { f.wander = "toSeat"; const t = seatTarget(f.seat < 0 ? takeSeat(f) : f.seat); goto(f, { ...t, via: [S.walkway(9.2), S.walkway(-4.5), ...t.via] }); }
      else if (f.wander === "toSeat") { f.wander = "seat"; f.wanderAt = now + 15000 + Math.random() * 20000; }
    }
  }
  function animate() {
    if (!active) return;
    raf = requestAnimationFrame(animate);
    const dt = Math.min(clock.getDelta(), 0.05), t = clock.elapsedTime, now = performance.now();
    // Dev: turns to whoever stands at the counter, types while a conversation runs, scans the room otherwise
    const ap = assistant.userData.parts;
    let visitor = null, best = 5;
    for (const f of figures.values()) if ((f.phase === "brief" || f.phase === "report") && !f.path.length) { const d = f.group.position.distanceTo(assistant.position); if (d < best) { best = d; visitor = f; } }
    if (visitor) {
      const yaw = Math.atan2(visitor.group.position.x - assistant.position.x, visitor.group.position.z - assistant.position.z);
      assistant.rotation.y += angDiff(assistant.rotation.y, yaw * 0.6) * Math.min(1, dt * 5);
      ap.head.rotation.y += (yaw * 0.4 - ap.head.rotation.y) * Math.min(1, dt * 6); ap.head.rotation.x = 0.05;
      ap.armR.rotation.x = -0.7 + Math.sin(t * 5) * 0.25; ap.armL.rotation.x = Math.sin(t * 1.3) * 0.05; monitor.material.emissiveIntensity = 0.4;
    } else {
      assistant.rotation.y += angDiff(assistant.rotation.y, 0) * Math.min(1, dt * 4);
      if (A.active) { ap.armL.rotation.x = -1.1 + Math.sin(t * 14) * 0.12; ap.armR.rotation.x = -1.1 + Math.cos(t * 13) * 0.12; ap.head.rotation.x = 0.12; ap.head.rotation.y += (0 - ap.head.rotation.y) * 0.1; monitor.material.emissiveIntensity = 0.9 + Math.sin(t * 7) * 0.3; }
      else { ap.armL.rotation.x = Math.sin(t * 1.3) * 0.05; ap.armR.rotation.x = -Math.sin(t * 1.3) * 0.05; ap.head.rotation.x = 0; ap.head.rotation.y = Math.sin(t * 0.7) * 0.3; monitor.material.emissiveIntensity = 0.3; }
    }
    if (A.say && now > A.sayUntil) { A.say = ""; setBubble(A, ""); }
    for (const f of figures.values()) {
      const g = f.group, p = g.userData.parts;
      tick(f, now);
      if (f.path.length) {
        const next = f.path[0], dist = g.position.distanceTo(next);
        if (dist < 0.08) { f.path.shift(); continue; }
        const dir = next.clone().sub(g.position).normalize();
        g.position.add(dir.multiplyScalar(Math.min(dist, WALK * dt))); g.position.y = 0;
        g.rotation.y = Math.atan2(dir.x, dir.z);
        const s = Math.sin(t * 9 + f.seed);
        p.legL.rotation.x = s * 0.6; p.legR.rotation.x = -s * 0.6; p.armL.rotation.x = -s * 0.5; p.armR.rotation.x = s * 0.5; p.head.rotation.set(0, 0, 0);
        if (f.crate) p.armL.rotation.x = p.armR.rotation.x = -1.3;
        continue;
      }
      let face = f.faceTo;
      if (f.phase === "brief" || f.phase === "report") face = Math.atan2(assistant.position.x - g.position.x, assistant.position.z - g.position.z);
      g.rotation.y += angDiff(g.rotation.y, face) * Math.min(1, dt * 6);
      const seated = (f.phase === "work" && !!f.desk && f.run.status === "running") || (f.phase === "lounge" && f.wander === "seat" && !!SEATS[f.seat]?.sit);
      const talking = f.phase === "brief" || f.phase === "report";
      g.position.y = pose(p, f, t, seated, talking);
      if (f.phase === "work" && f.desk && f.run.status === "running") f.desk.userData.screen.material.emissiveIntensity = 0.9 + Math.sin(t * 7 + f.seed) * 0.3;
    }
    // hover over the 3D people (bubbles handle their own hover)
    ray.setFromCamera(mouse, camera);
    const hit = ray.intersectObjects([...figures.values()].map((f) => f.group).concat([assistant]), true)[0];
    const fig = hit ? hit.object.userData.figure : null;
    const f = fig === assistant ? A : (fig ? [...figures.values()].find((x) => x.group === fig) : null);
    if (f !== hovered) {
      hovered = f; renderer.domElement.style.cursor = f && !f.assistant ? "pointer" : "";
      if (f) showTip(f); else hideTip();
    }
    controls.update();
    renderer.render(scene, camera);
    placeLabels();
  }

  function resize() { const w = container.clientWidth || 800, h = container.clientHeight || 500; renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix(); }
  new ResizeObserver(resize).observe(container);
  renderer.domElement.addEventListener("pointermove", (e) => { const r = renderer.domElement.getBoundingClientRect(); mouse.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1); if (hovered) placeTip(e.clientX, e.clientY); });
  renderer.domElement.addEventListener("pointerleave", () => mouse.set(-2, -2));
  renderer.domElement.addEventListener("click", () => { if (hovered && !hovered.assistant) onSelect?.(hovered.run.id); });

  function setActive(on) { if (on === active) return; active = on; if (on) { resize(); clock.getDelta(); animate(); } else cancelAnimationFrame(raf); }
  function dispose() { setActive(false); renderer.dispose(); overlay.remove(); container.innerHTML = ""; }
  resize();
  layout([], []);
  return { update, live, say, setActive, dispose, scene, camera };
}

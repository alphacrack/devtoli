// Pure formatting helpers and minimal markdown renderer shared by the cockpit.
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

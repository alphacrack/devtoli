import test from "node:test";
import assert from "node:assert/strict";
import { esc, short, ago, fmtCost, fmtDur, md } from "../app/static/format.js";

test("esc escapes all five HTML special characters and handles nullish values", () => {
  assert.equal(esc("&<>\"'"), "&amp;&lt;&gt;&quot;&#39;");
  assert.equal(esc("plain text"), "plain text");
  assert.equal(esc(null), "");
  assert.equal(esc(undefined), "");
});

test("short extracts repo name from owner/repo and preserves bare names", () => {
  assert.equal(short("alphacrack/devtoli"), "devtoli");
  assert.equal(short("standalone"), "standalone");
  assert.equal(short(""), "");
  assert.equal(short(null), null);
});

test("fmtCost uses 3 decimals below $0.10 and 2 decimals at or above $0.10", () => {
  assert.equal(fmtCost(null), "");
  assert.equal(fmtCost(undefined), "");
  assert.equal(fmtCost(0.0042), "$0.004");
  assert.equal(fmtCost(0.095), "$0.095");
  assert.equal(fmtCost(0.1), "$0.10");
  assert.equal(fmtCost(1.256), "$1.26");
});

test("fmtDur formats seconds, minutes+seconds, and hours+minutes", () => {
  assert.equal(fmtDur(""), "");
  assert.equal(fmtDur(null), "");
  assert.equal(fmtDur("2026-10-20T10:00:00Z", "2026-10-20T10:00:45Z"), "45s");
  assert.equal(fmtDur("2026-10-20T10:00:00Z", "2026-10-20T10:02:05Z"), "2m 5s");
  assert.equal(fmtDur("2026-10-20T10:00:00Z", "2026-10-20T12:15:00Z"), "2h 15m");
});

test("ago formats relative timestamps across minutes, hours, and days", () => {
  assert.equal(ago(""), "");
  const now = Date.now();
  assert.equal(ago(new Date(now - 10_000).toISOString()), "just now");
  assert.equal(ago(new Date(now - 5 * 60_000).toISOString()), "5m ago");
  assert.equal(ago(new Date(now - 3 * 3600_000).toISOString()), "3h ago");
  assert.equal(ago(new Date(now - 2 * 86400_000).toISOString()), "2d ago");
});

test("md renders headings, lists, inline code, fenced blocks, and escapes raw HTML", () => {
  assert.equal(md("# Title\n\n## Subtitle"), "<h1>Title</h1><h2>Subtitle</h2>");
  assert.equal(
    md("- first\n- [x] done\n- [ ] todo"),
    '<ul><li>first</li><li><input type="checkbox" disabled checked> done</li><li><input type="checkbox" disabled > todo</li></ul>'
  );
  assert.equal(md("Run `pytest -q` and **ship**"), "<p>Run <code>pytest -q</code> and <strong>ship</strong></p>");
  assert.equal(md("```python\nprint('<ok>')\n```"), "<pre><code>print(&#39;&lt;ok&gt;&#39;)\n</code></pre>");
  assert.equal(md('<script>alert("xss")</script>'), "<p>&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;</p>");
});

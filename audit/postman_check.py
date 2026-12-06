"""Build and run a Postman CLI check for one statement.

The collection uploads the original file(s) to the local extractor
(/extract-sales-statement, or /extract-sales-statement-multi for several page
images) and asserts every truth.json row + printed total in pm.test blocks.
Postman CLI exits non-zero when any assertion fails.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import List

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

_TEST_JS = r"""
const truth = __TRUTH__;
const FIELDS = ["opening_qty","opening_value","receipts_qty","receipts_value","sales_qty","sales_value","closing_qty","closing_value"];
pm.test("HTTP 200", () => pm.response.to.have.status(200));
let body = {};
try { body = pm.response.json(); } catch (e) {}
let items = [];
if (Array.isArray(body.statements) && body.statements.length) body.statements.forEach(s => items.push(...(s.line_items || [])));
else items = body.line_items || [];
const norm = s => String(s || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
const grams = s => { const g = new Map(); for (let i = 0; i < s.length - 1; i++) { const k = s.slice(i, i + 2); g.set(k, (g.get(k) || 0) + 1); } return g; };
const dice = (a, b) => { if (a === b) return 1; if (a.length < 2 || b.length < 2) return 0; const A = grams(a), B = grams(b); let hit = 0; A.forEach((n, k) => { hit += Math.min(n, B.get(k) || 0); }); return 2 * hit / (a.length + b.length - 2); };
const val = (it, k) => { let v = it ? it[k] : null; if ((v === undefined) && it && it.extra) v = it.extra[k]; return (v === null || v === undefined || v === "") ? null : Number(v); };
const eq = (a, b) => (a === null && b === null) || (a !== null && b !== null && Math.abs(a - b) <= Math.max(0.05, 0.001 * Math.max(Math.abs(a), Math.abs(b))));
const used = new Set();
pm.test(`row count = ${truth.line_items.length}`, () => pm.expect(items.length).to.eql(truth.line_items.length));
truth.line_items.forEach((t, idx) => {
  const n = norm(t.product_name);
  let best = -1, score = 0;
  items.forEach((it, j) => {
    if (used.has(j)) return;
    const a = norm(it.product_name), b = norm(String(it.product_name || "") + String(it.packing || ""));
    let s = Math.max(dice(n, a), dice(n, b));
    // Pack glued onto either name ("BRESOL SUP." vs "BRESOL SUP. 100ML.") is the same product.
    if (n.length >= 6 && (a.startsWith(n) || n.startsWith(a) || b.startsWith(n) || n.startsWith(b))) s = Math.max(s, 0.95);
    if (s > score) { score = s; best = j; }
  });
  const hit = score >= 0.8 ? items[best] : null;
  if (hit) used.add(best);
  pm.test(`row ${idx + 1}: ${t.product_name}`, () => {
    pm.expect(hit, `product not found (best similarity ${score.toFixed(2)})`).to.be.ok;
    const bad = [];
    FIELDS.forEach(k => { if (t[k] === undefined || t[k] === null) return; const g = val(hit, k); if (!eq(g, Number(t[k]))) bad.push(`${k}: expected ${t[k]} got ${g}`); });
    pm.expect(bad, bad.join(" | ")).to.eql([]);
  });
});
const tot = truth.totals || {};
Object.keys(tot).forEach(k => {
  if (tot[k] === null || tot[k] === undefined || !FIELDS.includes(k)) return;
  const sum = items.reduce((a, it) => a + (val(it, k) || 0), 0);
  pm.test(`total ${k} = ${tot[k]}`, () => pm.expect(eq(Math.round(sum * 100) / 100, Number(tot[k])), `line sum ${sum}`).to.be.true);
});
"""


def endpoint_for(files: List[Path]) -> str:
    if len(files) > 1 and all(f.suffix.lower() in IMAGE_EXT for f in files):
        return "/extract-sales-statement-multi"
    return "/extract-sales-statement"


def build_collection(sid: int, files: List[Path], truth: dict, local_api: str) -> dict:
    ep = endpoint_for(files)
    if ep.endswith("-multi"):
        form = [{"key": "files[]", "type": "file", "src": f.name} for f in files]
        form += [{"key": "is_multi_page", "value": "true", "type": "text"}]
    else:
        form = [{"key": "file", "type": "file", "src": files[0].name}]
    slim_truth = {"line_items": truth.get("line_items") or [], "totals": truth.get("totals") or {}}
    return {
        "info": {"name": f"stockist-audit-{sid}",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": [{
            "name": f"extract statement {sid}",
            "request": {"method": "POST", "url": f"{local_api}{ep}",
                        "header": [{"key": "X-Request-ID", "value": f"audit-{sid}"}],
                        "body": {"mode": "formdata", "formdata": form}},
            "event": [{"listen": "test", "script": {
                "type": "text/javascript",
                "exec": _TEST_JS.replace("__TRUTH__", json.dumps(slim_truth)).splitlines()}}],
        }],
    }


def run_postman(sid: int, files: List[Path], truth: dict, local_api: str, out_dir: Path) -> dict:
    exe = shutil.which("postman")
    if not exe:
        return {"ok": False, "error": "postman CLI not found on PATH"}
    out_dir.mkdir(parents=True, exist_ok=True)
    coll = out_dir / "postman_collection.json"
    coll.write_text(json.dumps(build_collection(sid, files, truth, local_api), indent=1), encoding="utf-8")
    cmd = [exe, "collection", "run", str(coll), "--working-dir", str(files[0].parent),
           "--timeout-request", "900000", "--color", "off"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    log = (proc.stdout or "") + (proc.stderr or "")
    (out_dir / "postman_output.txt").write_text(log, encoding="utf-8")
    failed = [ln.strip() for ln in log.splitlines() if "AssertionError" in ln or ln.strip().startswith(("✗", "x ", "×"))]
    return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "failed_lines": failed[:40],
            "collection": str(coll), "log": str(out_dir / "postman_output.txt")}

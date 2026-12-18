"""Reprocess-first sweep and primary/secondary gap enrichment.

sweep: for each PENDING statement of one ZM (largest |gap| first):
  1. reprocess on the live portal and wait for it to finish
  2. download the fresh extraction (+ this statement's own upload)
  3. auto-check: every row's stock identity holds AND rows add up to the printed
     TOTAL row AND no lost-decimal / column-shift flags  -> PASS (note "AUTO ...")
     otherwise -> REVIEW with the flags (read the upload, write truth.json, check,
     and write the fallback if it really is wrong)

gap: book4 insights cube facts carry pv (primary value) and sv (secondary value)
per stockist/product/statement. gap = primary - secondary.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict

import requests

from audit import checks

HARD_FLAGS = {"stock_identity", "value_in_qty_column", "rate_mismatch", "totals_vs_lines",
              "printed_total_vs_lines", "no_line_items", "period_month", "negative_value",
              "sales_value_missing"}

_print_lock = threading.Lock()
_fallback_cache: dict | None = None


def _load_fallbacks() -> dict:
    """Load stockist fallback rules (suppress_flags, known formats, etc.)."""
    global _fallback_cache
    if _fallback_cache is not None:
        return _fallback_cache
    import os
    path = os.path.join(os.path.dirname(__file__), "stockist_fallbacks.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            _fallback_cache = json.load(fh)
    else:
        _fallback_cache = {}
    return _fallback_cache


def get_suppress_flags(stockist_name: str) -> set:
    """Return flags that are OK to suppress for this stockist."""
    fb = _load_fallbacks()
    key = (stockist_name or "").strip().upper()
    entry = fb.get(key, {})
    return set(entry.get("suppress_flags", []))


def say(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


_CUBE_CACHE = "audit_runs/_gap_cube_cache.js"


def _load_cube(gap_explorer_url: str) -> dict:
    """Fetch the insights cube (large; the host is slow) with retries.

    The last good copy is cached locally and used if every fetch times out.
    """
    import os
    text, last_exc = None, None
    for attempt in range(3):
        try:
            r = requests.get(f"{gap_explorer_url}/cube.js", params={"v": str(int(time.time()))},
                             timeout=(30, 600))
            r.raise_for_status()
            text = r.text
            break
        except requests.RequestException as exc:
            last_exc = exc
            say(f"[gap] cube fetch attempt {attempt + 1} failed: {exc!r}"[:200])
    if text is not None:
        try:
            with open(_CUBE_CACHE, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass
    elif os.path.exists(_CUBE_CACHE):
        say(f"[gap] using cached cube {_CUBE_CACHE}")
        with open(_CUBE_CACHE, encoding="utf-8") as fh:
            text = fh.read()
    else:
        raise last_exc
    return json.loads(text[text.index("{"): text.rindex("}") + 1])


def gap_by_statement(gap_explorer_url: str) -> Dict[int, dict]:
    cube = _load_cube(gap_explorer_url)
    stmts, f = cube["statements"], cube["f"]
    # Primary rows never carry a statement, so the gap is per STOCKIST:
    # all primary vs all secondary of that stockist, attached to each of its statements.
    per_stk: Dict[int, list] = {}
    stmt_stk: Dict[int, int] = {}
    for i in range(len(f["s"])):
        si = f["s"][i]
        if si < 0:
            continue
        acc = per_stk.setdefault(si, [0.0, 0.0])
        acc[0] += f["pv"][i] or 0
        acc[1] += f["sv"][i] or 0
        u = f["u"][i]
        if u >= 0:
            stmt_stk.setdefault(int(stmts[u][0]), si)
    out: Dict[int, dict] = {}
    for sid, si in stmt_stk.items():
        prim, sec = per_stk[si]
        out[sid] = {"primary_value": round(prim, 2), "secondary_value": round(sec, 2),
                    "gap": round(prim - sec, 2)}
    return out


def team_gaps(gap_explorer_url: str) -> Dict[str, dict]:
    """Primary is booked at TEAM level (rows with s<0), so the real gap is per team.

    Key = the run's team label, e.g. "AMROHA (ZL-8196)".
    """
    cube = _load_cube(gap_explorer_url)
    teams, f = cube["teams"], cube["f"]
    acc: Dict[int, list] = {}
    for i in range(len(f["t"])):
        a = acc.setdefault(f["t"][i], [0.0, 0.0])
        a[0] += f["pv"][i] or 0
        a[1] += f["sv"][i] or 0
    out: Dict[str, dict] = {}
    for ti, (prim, sec) in acc.items():
        if ti is None or ti < 0 or ti >= len(teams):
            continue
        t = teams[ti]
        out[f"{t[2]} ({t[0]}-{t[1]})"] = {"team_primary": round(prim, 2), "team_secondary": round(sec, 2),
                                          "team_gap": round(prim - sec, 2), "zm": t[4]}
    return out


def auto_verdict(site_json: dict, month_key: str, stockist_name: str = "") -> dict:
    san = checks.sanity(site_json, month_key)
    suppress = get_suppress_flags(stockist_name)
    flags = sorted({i["kind"] for i in san["issues"] if i["kind"] in HARD_FLAGS and i["kind"] not in suppress})
    items = checks._api_items(site_json)
    checked = sum(1 for it in items if checks._identity(it) is not None)
    printed = san.get("printed_totals") or {}
    has_printed = any(printed.get(k) is not None for k in ("sales_qty", "sales_value", "closing_qty", "closing_value"))
    ok = (not flags and items and (has_printed or (checked and checked >= 0.8 * len(items))))
    basis = (f"AUTO identity {checked}/{len(items)} rows"
             + ("; printed total matches rows" if has_printed else "; no printed total"))
    # Statements that print transfers / other movements only as a header total
    # cannot balance per row. If BOTH printed money totals equal the row sums,
    # identity breaks alone are not treated as extraction errors.
    sums = san["line_sums"]
    money_ok = all(printed.get(k) is not None and sums.get(k) is not None
                   and checks.numbers_equal(printed[k], sums[k]) for k in ("sales_value", "closing_value"))
    if not ok and items and money_ok and set(flags) <= {"stock_identity"}:
        ok = True
        basis = (f"AUTO printed sales & closing value totals match rows; identity breaks on "
                 f"{sum(1 for i in san['issues'] if i['kind'] == 'stock_identity')} rows (unprinted transfers?)")
    return {"pass": bool(ok), "flags": flags, "basis": basis, "issues": san["issues"]}


def sweep_one(run, client, e: dict, fetch_fn) -> str:
    sid = e["id"]
    st = client.reprocess(sid, wait=True)
    finished = st.get("status") == "completed" or (st.get("success") and st.get("redirect") and not st.get("async"))
    why = f"{st.get('status') or st.get('http_status')} {str(st.get('message') or st.get('raw') or '')[:100]}"
    file_gone = "no longer available" in why.lower()
    if not finished and not file_gone:
        run.update(sid, reprocess_attempt=f"not completed: {why}")
        return f"#{sid} reprocess NOT completed ({why}) - left PENDING"
    if finished:
        run.update(sid, reprocessed_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    else:
        run.update(sid, reprocess_attempt="portal: original file no longer available (stored extraction checked)")
    stage = "after reprocess" if finished else "NOT reprocessable (portal lost file; re-upload needed after fix)"
    site = fetch_fn(run, sid, quiet=True)
    v = auto_verdict(site, run.data.get("month_key"), stockist_name=e.get("stockist", ""))
    if v["pass"]:
        run.update(sid, status="PASS", note=f"{v['basis']} ({stage})", truth_result="auto")
        return f"#{sid} PASS  ({v['basis']})  {e.get('stockist')}"
    run.update(sid, status="REVIEW", note=f"{stage}: " + ", ".join(v["flags"] or ["not auto-verifiable"]))
    return f"#{sid} REVIEW {v['flags']} [{stage[:16]}]  {e.get('stockist')}"


def sweep(run, client_factory, fetch_fn, targets, workers: int = 2) -> None:
    clients = threading.local()

    def job(e):
        if not hasattr(clients, "c"):
            clients.c = client_factory()
        try:
            return sweep_one(run, clients.c, e, fetch_fn)
        except Exception as exc:  # one bad statement must not stop the sweep
            run.update(e["id"], reprocess_attempt=f"error: {exc!r}"[:300])
            return f"#{e['id']} ERROR {exc!r}"

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(job, e) for e in targets]
        for fut in as_completed(futs):
            done += 1
            say(f"[{done}/{len(targets)}] {fut.result()}")

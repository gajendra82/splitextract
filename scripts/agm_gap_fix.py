"""AGM-wise gap analysis and statement fix tool.

Downloads the explorer cube for a given month, finds stockists under a named
AGM whose secondary is well below primary, downloads their statement files,
runs local extraction, and reports which ones can be reprocessed to close the
gap.

Usage:
  python scripts/agm_gap_fix.py scan   --agm "rajiv kumar" --month 2026-11
  python scripts/agm_gap_fix.py test   --agm "rajiv kumar" --month 2026-11 [--top N]
  python scripts/agm_gap_fix.py report --agm "rajiv kumar" --month 2026-11
  python scripts/agm_gap_fix.py reprocess --agm "rajiv kumar" --month 2026-11 [--yes]

Commands:
  scan       Fetch cube, list all stockists with gap > threshold, save summary.
  test       Download files for top-N gap stockists, run local extraction,
             compare with live.  Results go to <agm_dir>/test_results.json.
  report     Print a table of tested stockists and recommended actions.
  reprocess  Reprocess statements where local extraction is confirmed better.
             Requires --yes to actually trigger reprocess on portal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from audit.config import settings  # noqa: E402
from audit.site import SiteClient  # noqa: E402

CUBE_BASE = "/storage/exports/book4-oct-insights"
OUT_ROOT = ROOT / "otc_corrections" / "agm"


def _site() -> SiteClient:
    cfg = settings()
    return SiteClient(cfg.base_url, cfg.username, cfg.password)


def _agm_dir(agm_name: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", agm_name.strip()).strip("_").upper()
    d = OUT_ROOT / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- cube fetch
def _fetch_cube(month: str) -> dict:
    """Download and parse the explorer cube JS for a given month."""
    cfg = settings()
    base = cfg.base_url.rstrip("/")
    cube_url = f"{base}{CUBE_BASE}/cube-{month}.js"

    import requests
    r = requests.get(cube_url, timeout=60)
    r.raise_for_status()
    raw = r.text.strip()
    if raw.startswith("window.__CUBE__="):
        raw = raw[len("window.__CUBE__="):]
    if raw.endswith(";"):
        raw = raw[:-1]
    return json.loads(raw)


def _agm_team_indices(cube: dict, agm_name: str) -> set:
    """Find team indices where the AGM column contains agm_name."""
    needle = agm_name.strip().upper()
    indices = set()
    for i, t in enumerate(cube["teams"]):
        for cell in t:
            if isinstance(cell, str) and needle in cell.upper():
                indices.add(i)
    return indices


def _aggregate_stockists(
    cube: dict, team_indices: set
) -> List[Dict[str, Any]]:
    """Aggregate primary/secondary by stockist for the given teams."""
    ft = cube["f"]["t"]
    fs = cube["f"]["s"]
    fu = cube["f"]["u"]
    fpv = cube["f"]["pv"]
    fsv = cube["f"]["sv"]
    stockists = cube["stockists"]
    statements = cube["statements"]

    agg: Dict[int, Dict] = defaultdict(
        lambda: {"pv": 0, "sv": 0, "stmts": set()}
    )
    for i in range(len(ft)):
        if ft[i] in team_indices:
            si = fs[i]
            agg[si]["pv"] += fpv[i]
            agg[si]["sv"] += fsv[i]
            if fu[i] >= 0:
                agg[si]["stmts"].add(fu[i])

    rows = []
    for si, d in agg.items():
        gap = d["pv"] - d["sv"]
        stmt_ids = sorted(
            statements[ui][0]
            for ui in d["stmts"]
            if 0 <= ui < len(statements)
        )
        rows.append({
            "stockist_code": stockists[si][0],
            "stockist_name": stockists[si][1],
            "primary": d["pv"],
            "secondary": d["sv"],
            "gap": gap,
            "gap_pct": round(gap / d["pv"] * 100, 1) if d["pv"] else 0,
            "has_statement": bool(d["stmts"]),
            "statement_ids": stmt_ids,
        })
    rows.sort(key=lambda r: r["gap"], reverse=True)
    return rows


# ---------------------------------------------------------------- scan
def cmd_scan(args):
    print(f"Fetching cube for {args.month} ...")
    cube = _fetch_cube(args.month)
    team_idx = _agm_team_indices(cube, args.agm)
    if not team_idx:
        print(f"No teams found for AGM '{args.agm}'")
        return
    print(f"Found {len(team_idx)} teams for {args.agm.upper()}")

    rows = _aggregate_stockists(cube, team_idx)
    agm_dir = _agm_dir(args.agm)

    total_pv = sum(r["primary"] for r in rows)
    total_sv = sum(r["secondary"] for r in rows)
    total_gap = total_pv - total_sv

    with_stmt = [r for r in rows if r["has_statement"] and r["gap"] > args.min_gap]
    no_stmt = [r for r in rows if not r["has_statement"] and r["gap"] > args.min_gap]

    print(f"\nTotal: Primary={total_pv:,.0f}  Secondary={total_sv:,.0f}  Gap={total_gap:,.0f} ({total_gap/total_pv*100:.1f}%)")
    print(f"Stockists with statement & gap>{args.min_gap:,.0f}: {len(with_stmt)}  (gap={sum(r['gap'] for r in with_stmt):,.0f})")
    print(f"Stockists without statement & gap>{args.min_gap:,.0f}: {len(no_stmt)}  (gap={sum(r['gap'] for r in no_stmt):,.0f})")

    print(f"\n{'Code':>8s} {'Name':35s} {'Primary':>12s} {'Secondary':>12s} {'Gap':>12s} {'%':>5s} {'Stmts':>5s}")
    print("-" * 85)
    for r in with_stmt[:args.top]:
        print(
            f"{r['stockist_code']:>8s} {r['stockist_name'][:35]:35s} "
            f"{r['primary']:>12,.0f} {r['secondary']:>12,.0f} "
            f"{r['gap']:>12,.0f} {r['gap_pct']:>4.0f}% "
            f"{len(r['statement_ids']):>5d}"
        )

    scan_file = agm_dir / f"scan_{args.month}.json"
    scan_data = {
        "agm": args.agm.upper(),
        "month": args.month,
        "teams": len(team_idx),
        "total_primary": total_pv,
        "total_secondary": total_sv,
        "total_gap": total_gap,
        "stockists_with_statement": with_stmt,
        "stockists_without_statement": no_stmt[:50],
    }
    scan_file.write_text(json.dumps(scan_data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved: {scan_file}")


# ---------------------------------------------------------------- test
def cmd_test(args):
    agm_dir = _agm_dir(args.agm)
    scan_file = agm_dir / f"scan_{args.month}.json"
    if not scan_file.exists():
        print("Run 'scan' first.")
        return

    scan = json.loads(scan_file.read_text(encoding="utf-8"))
    candidates = scan["stockists_with_statement"][:args.top]
    if not candidates:
        print("No candidates to test.")
        return

    site = _site()
    site.login()
    cfg = settings()
    local_api = cfg.local_api

    import requests as req

    results_file = agm_dir / f"test_results_{args.month}.json"
    results: List[dict] = []
    if results_file.exists():
        results = json.loads(results_file.read_text(encoding="utf-8"))
    tested_ids = {r["statement_id"] for r in results}

    for i, cand in enumerate(candidates):
        for sid in cand["statement_ids"]:
            if sid in tested_ids:
                print(f"[{i+1}/{len(candidates)}] {sid} {cand['stockist_name'][:30]} — already tested, skip")
                continue

            print(f"[{i+1}/{len(candidates)}] {sid} {cand['stockist_name'][:30]} (gap={cand['gap']:,.0f}) ...")

            # 1. Get live extraction
            try:
                live = site.statement_json(sid)
            except Exception as e:
                print(f"  SKIP live JSON error: {e}")
                continue
            live_items = live.get("line_items", [])
            live_method = live.get("totals", {}).get("extra", {}).get("extraction_method", "?")
            live_sv = sum(float(it.get("sales_value", 0) or 0) for it in live_items)
            live_has_sv = any(
                it.get("sales_value") not in (None, 0, "0", "")
                for it in live_items
            )

            # 2. Download file(s)
            try:
                meta = site.statement_meta(sid)
                batch_id = meta.get("batch_id")
                files = site.batch_files(batch_id) if batch_id else []
            except Exception as e:
                print(f"  SKIP meta/files error: {e}")
                continue

            local_files = []
            for fi in files:
                fname = fi["name"]
                dest = agm_dir / f"{sid}_{fname}"
                if not dest.exists():
                    try:
                        site.download(fi["download_url"], dest)
                    except Exception as e:
                        print(f"  SKIP download error for {fname}: {e}")
                        continue
                local_files.append(dest)

            # 3. Run local extraction on first file
            local_sv = 0
            local_rows = 0
            local_method = "?"
            local_has_sv = False
            if local_files:
                fpath = local_files[0]
                try:
                    resp = req.post(
                        f"{local_api}/extract-sales-statement",
                        files={"file": (fpath.name, fpath.read_bytes())},
                        data={"use_blob_storage": "false"},
                        timeout=300,
                    )
                    local_data = resp.json()
                    local_items = local_data.get("line_items", [])
                    local_rows = len(local_items)
                    local_method = local_data.get("totals", {}).get("extra", {}).get("extraction_method", "?")
                    local_sv = sum(float(it.get("sales_value", 0) or 0) for it in local_items)
                    local_has_sv = any(
                        it.get("sales_value") not in (None, 0, "0", "")
                        for it in local_items
                    )
                    # Save local JSON
                    local_json = agm_dir / f"{sid}_local.json"
                    local_json.write_text(
                        json.dumps(local_data, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception as e:
                    print(f"  Local extraction error: {e}")

            # 4. Classify
            sv_improved = local_sv > live_sv * 1.2 and local_sv > 1000
            rows_improved = local_rows > len(live_items) * 1.2
            if sv_improved:
                action = "REPROCESS"
            elif not live_has_sv and not local_has_sv:
                action = "NO_SV_FORMAT"
            elif rows_improved:
                action = "REPROCESS_ROWS"
            else:
                action = "NO_CHANGE"

            rec = {
                "statement_id": sid,
                "stockist_code": cand["stockist_code"],
                "stockist_name": cand["stockist_name"],
                "primary": cand["primary"],
                "gap": cand["gap"],
                "live_rows": len(live_items),
                "live_sv": live_sv,
                "live_method": live_method,
                "live_has_sv": live_has_sv,
                "local_rows": local_rows,
                "local_sv": local_sv,
                "local_method": local_method,
                "local_has_sv": local_has_sv,
                "action": action,
                "file_types": [f.suffix.upper().lstrip(".") for f in local_files],
            }
            results.append(rec)
            tested_ids.add(sid)

            tag = "✓" if action.startswith("REPROCESS") else "—"
            print(
                f"  {tag} live={len(live_items)}rows sv={live_sv:,.0f} | "
                f"local={local_rows}rows sv={local_sv:,.0f} | {action}"
            )

            # Save after each test
            results_file.write_text(
                json.dumps(results, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    print(f"\nResults saved: {results_file}")
    _print_report(results)


# ---------------------------------------------------------------- report
def _print_report(results: List[dict]):
    reprocess = [r for r in results if r["action"].startswith("REPROCESS")]
    no_sv = [r for r in results if r["action"] == "NO_SV_FORMAT"]
    no_change = [r for r in results if r["action"] == "NO_CHANGE"]

    print(f"\n{'='*90}")
    print(f"REPROCESS ({len(reprocess)} stockists, recoverable gap ≈ {sum(r['local_sv'] - r['live_sv'] for r in reprocess):,.0f})")
    print(f"{'='*90}")
    print(f"{'StmtID':>8s} {'Name':30s} {'Gap':>10s} {'LiveSV':>10s} {'LocalSV':>10s} {'Gain':>10s} {'Method':20s}")
    for r in sorted(reprocess, key=lambda x: x["local_sv"] - x["live_sv"], reverse=True):
        gain = r["local_sv"] - r["live_sv"]
        print(
            f"{r['statement_id']:>8d} {r['stockist_name'][:30]:30s} "
            f"{r['gap']:>10,.0f} {r['live_sv']:>10,.0f} {r['local_sv']:>10,.0f} "
            f"{gain:>+10,.0f} {r['local_method'][:20]}"
        )

    if no_sv:
        print(f"\nNO_SV_FORMAT ({len(no_sv)}) — source lacks per-product sales values:")
        for r in no_sv:
            print(f"  {r['statement_id']:>8d} {r['stockist_name'][:30]:30s} gap={r['gap']:>10,.0f} {r['live_method']}")

    if no_change:
        print(f"\nNO_CHANGE ({len(no_change)}) — local same as live:")
        for r in no_change:
            print(f"  {r['statement_id']:>8d} {r['stockist_name'][:30]:30s} gap={r['gap']:>10,.0f} live_sv={r['live_sv']:,.0f}")


def cmd_report(args):
    agm_dir = _agm_dir(args.agm)
    results_file = agm_dir / f"test_results_{args.month}.json"
    if not results_file.exists():
        print("Run 'test' first.")
        return
    results = json.loads(results_file.read_text(encoding="utf-8"))
    _print_report(results)


# ---------------------------------------------------------------- reprocess
def cmd_reprocess(args):
    agm_dir = _agm_dir(args.agm)
    results_file = agm_dir / f"test_results_{args.month}.json"
    if not results_file.exists():
        print("Run 'test' first.")
        return
    results = json.loads(results_file.read_text(encoding="utf-8"))
    reprocess = [r for r in results if r["action"].startswith("REPROCESS")]
    if not reprocess:
        print("No statements to reprocess.")
        return

    total_gain = sum(r["local_sv"] - r["live_sv"] for r in reprocess)
    print(f"{len(reprocess)} statements to reprocess (est. SV gain: {total_gain:,.0f})")
    for r in reprocess:
        gain = r["local_sv"] - r["live_sv"]
        print(f"  {r['statement_id']} {r['stockist_name'][:30]} gain={gain:+,.0f}")

    if not args.yes:
        print("\nAdd --yes to actually reprocess on the portal.")
        return

    site = _site()
    site.login()
    for r in reprocess:
        sid = r["statement_id"]
        print(f"\nReprocessing {sid} {r['stockist_name'][:30]} ...")
        try:
            site.reprocess(sid)
            print(f"  Done.")
            r["action"] = "REPROCESSED"
        except Exception as e:
            print(f"  ERROR: {e}")
            r["action"] = f"REPROCESS_FAILED: {e}"

    results_file.write_text(
        json.dumps(results, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"\nUpdated: {results_file}")


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description="AGM-wise gap analysis and fix tool")
    p.add_argument("command", choices=["scan", "test", "report", "reprocess"])
    p.add_argument("--agm", required=True, help="AGM name (e.g. 'rajiv kumar')")
    p.add_argument("--month", required=True, help="Month key (e.g. 2026-11)")
    p.add_argument("--min-gap", type=int, default=50000, help="Minimum gap to include (default 50000)")
    p.add_argument("--top", type=int, default=30, help="Top N stockists to test (default 30)")
    p.add_argument("--yes", action="store_true", help="Actually execute reprocess")
    args = p.parse_args()

    {"scan": cmd_scan, "test": cmd_test, "report": cmd_report, "reprocess": cmd_reprocess}[args.command](args)


if __name__ == "__main__":
    main()

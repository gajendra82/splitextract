"""Stockist statement audit CLI.

Walks Month -> Division -> AGM -> ZM -> RM -> Team -> Stockist -> Statement
on the live portal, compares each uploaded statement against its stored
extraction, and keeps audit_runs/<run>/tracker.xlsx up to date.

Typical loop (see docs/STOCKIST_AUDIT_PLAYBOOK.md):
  python scripts/stockist_audit.py queue --month oct --division zeal --agm "vijay dixit"
  python scripts/stockist_audit.py next            # fetches the next PENDING statement
  ... read the original file, write truth.json ...
  python scripts/stockist_audit.py check <id>      # PASS / FAIL vs portal extraction
  python scripts/stockist_audit.py local <id>      # after a code fix: local API vs truth
  python scripts/stockist_audit.py postman <id>    # Postman CLI confirmation
  python scripts/stockist_audit.py propose-delete <id> --reason poor_image_quality
  python scripts/stockist_audit.py delete --apply --yes
  python scripts/stockist_audit.py reprocess --all-fixed --yes
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from audit import checks  # noqa: E402
from audit.config import normalize_division, normalize_month, settings, slug  # noqa: E402
from audit.hierarchy import build_queue, list_agms, tree_summary  # noqa: E402
from audit.site import DELETE_REASONS, SiteClient  # noqa: E402
from audit.store import CHECKABLE, REPROCESS_READY, Run, now  # noqa: E402

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
SHEET_EXT = {".xls", ".xlsx", ".xlsm", ".csv", ".txt", ".prn", ".tsv"}


# ----------------------------------------------------------------- helpers
def _client() -> SiteClient:
    cfg = settings()
    return SiteClient(cfg.base_url, cfg.username, cfg.password)


def _current_pointer() -> Path:
    return settings().runs_dir / "CURRENT"


def _open_run(name: str = "") -> Run:
    runs = settings().runs_dir
    if not name:
        ptr = _current_pointer()
        if not ptr.exists():
            raise SystemExit("No current run. Start one with: queue --month oct --division zeal --agm \"...\"")
        name = ptr.read_text(encoding="utf-8").strip()
    path = runs / name
    if not (path / "state.json").exists():
        raise SystemExit(f"Run {name} not found under {runs}")
    return Run(path)


def _dump(obj, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _context_line(e: dict) -> str:
    return (f"#{e['id']}  [{e['status']}]  {e.get('stockist')} ({e.get('stockist_code')})\n"
            f"   ZM {e.get('zm')} > RM {e.get('rm')} > Team {e.get('team')}\n"
            f"   file={e.get('file')} kind={e.get('kind')} pages={e.get('pages')} "
            f"uploader={e.get('uploader')} portal_status={e.get('portal_status')}"
            f"{'  DUPLICATE' if e.get('duplicate') else ''}")


def _source_files(sdir: Path) -> list:
    fdir = sdir / "files"
    return sorted(p for p in fdir.iterdir() if p.is_file()) if fdir.exists() else []


# ------------------------------------------------------------ view builders
def _make_views(src: Path, vdir: Path) -> list:
    """Page images / strips / text dumps that are easy to read side by side."""
    out = []
    ext = src.suffix.lower()
    vdir.mkdir(parents=True, exist_ok=True)
    try:
        if ext == ".pdf":
            import fitz  # PyMuPDF
            doc = fitz.open(str(src))
            for i, page in enumerate(doc):
                if i >= 30:
                    break
                txt = page.get_text("text")
                p = vdir / f"{src.stem}_p{i + 1}.png"
                page.get_pixmap(matrix=fitz.Matrix(2, 2)).save(str(p))
                out.append(p)
                out += _strips(p, vdir)
                if txt.strip():
                    t = vdir / f"{src.stem}_p{i + 1}.txt"
                    t.write_text(txt, encoding="utf-8")
                    out.append(t)
        elif ext in IMAGE_EXT:
            from PIL import Image, ImageOps
            img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
            p = vdir / f"{src.stem}_upright.jpg"
            img.save(p, quality=92)
            out.append(p)
            out += _strips(p, vdir)
        elif ext in SHEET_EXT:
            t = vdir / f"{src.stem}.txt"
            t.write_text(_sheet_text(src), encoding="utf-8")
            out.append(t)
    except Exception as exc:  # keep going - the original is still in files/
        note = vdir / f"{src.stem}_view_error.txt"
        note.write_text(f"Could not build view: {exc!r}", encoding="utf-8")
        out.append(note)
    return out


def _strips(img_path: Path, vdir: Path, parts: int = 3) -> list:
    """Overlapping horizontal strips so small digits stay legible."""
    from PIL import Image
    img = Image.open(img_path)
    w, h = img.size
    if h < 1600:
        return []
    out, step, overlap = [], h // parts, int(h * 0.06)
    for i in range(parts):
        top, bottom = max(0, i * step - overlap), min(h, (i + 1) * step + overlap)
        crop = img.crop((0, top, w, bottom))
        if crop.width > 2400:
            crop = crop.resize((2400, int(crop.height * 2400 / crop.width)))
        p = vdir / f"{img_path.stem}_strip{i + 1}.jpg"
        crop.save(p, quality=92)
        out.append(p)
    return out


def _sheet_text(src: Path) -> str:
    ext = src.suffix.lower()
    raw = src.read_bytes()
    if ext in (".xlsx", ".xlsm") or raw[:2] == b"PK":
        from openpyxl import load_workbook
        wb = load_workbook(src, read_only=True, data_only=True)
        lines = []
        for ws in wb.worksheets:
            lines.append(f"=== sheet {ws.title}")
            for row in ws.iter_rows(values_only=True):
                if any(c not in (None, "") for c in row):
                    lines.append(" | ".join("" if c is None else str(c) for c in row))
        return "\n".join(lines)
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        import xlrd
        book = xlrd.open_workbook(file_contents=raw)
        lines = []
        for sh in book.sheets():
            lines.append(f"=== sheet {sh.name}")
            for r in range(sh.nrows):
                vals = sh.row_values(r)
                if any(v not in ("", None) for v in vals):
                    lines.append(" | ".join(str(v) for v in vals))
        return "\n".join(lines)
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ----------------------------------------------------------------- commands
def cmd_agms(a):
    cfg = settings()
    cube = SiteClient.fetch_cube(cfg.explorer_url)  # public, no login
    div = normalize_division(a.division) if a.division else ""
    for label, (d, n) in sorted(list_agms(cube, div).items(), key=lambda x: (x[1][0], x[0])):
        print(f"{d:4} {label}  ({n} teams)")


def cmd_queue(a):
    cfg = settings()
    div = normalize_division(a.division)
    month = normalize_month(a.month)
    cube = SiteClient.fetch_cube(cfg.explorer_url)
    cube_month = cube["meta"].get("month_key", "")
    if month[-2:] != cube_month[-2:] or (not month.startswith("*") and month != cube_month):
        raise SystemExit(f"Explorer data is for {cube['meta'].get('month')} ({cube_month}); "
                         f"you asked for {a.month}. Point GS_EXPLORER_URL at that month's explorer.")
    queue = build_queue(cube, div, a.agm)
    name = f"{cube_month}_{div}_{slug(queue['agm'])}"
    run = Run.create_or_merge(cfg.runs_dir / name, queue)
    _current_pointer().write_text(name, encoding="utf-8")
    print(tree_summary(queue))
    print(f"\nRun: {run.dir}\nNew statements added: {run.added}")
    print(f"Tracker: {run.export_excel()}")


def cmd_use(a):
    run = _open_run(a.run)
    _current_pointer().write_text(run.dir.name, encoding="utf-8")
    print(f"Current run: {run.dir.name}")


def cmd_status(a):
    run = _open_run(a.run)
    d = run.data
    print(f"{d['month']} / {d['division']} / {d['agm']}   ({run.dir})")
    for s, n in run.counts().items():
        if n:
            print(f"  {s:17} {n}")
    nxt = run.next_pending()
    if nxt:
        print("\nNext:\n" + _context_line(nxt))
    if a.list:
        print()
        for e in run.ordered():
            if a.list == "all" or e["status"] == a.list.upper():
                print(f"  {e['id']:>6} {e['status']:16} {e.get('stockist', '')[:40]:40} {e.get('note', '')[:60]}")


def cmd_next(a):
    run = _open_run(a.run)
    e = run.next_pending(skip_duplicates=a.skip_duplicates)
    if not e:
        print("No PENDING statements left in this run.")
        return
    print(_context_line(e))
    if not a.no_fetch:
        _fetch(run, e["id"])


def cmd_fetch(a):
    run = _open_run(a.run)
    _fetch(run, a.id)


def _fetch(run: Run, sid: int, quiet: bool = False):
    e = run.get(sid)
    sdir = run.statement_dir(sid)
    client = _client()
    page = client.statement_page(sid)
    meta = client.statement_meta(sid, page)
    site_json = client.statement_json(sid)
    _dump(site_json, sdir / "site.json")
    batch = client.batch_files(meta["batch_id"]) if meta.get("batch_id") else []
    files = batch
    if not e.get("multi_page"):
        own = [f for f in batch if f["name"] == e.get("file")]
        if own:
            files = own[:1]
        elif len(batch) > 1:
            print(f"WARNING: {e.get('file')!r} not found by name in batch {meta.get('batch_id')}; "
                  f"keeping all {len(batch)} files - check which one is this statement.")
    meta["batch_files"] = batch
    meta["files"] = files
    meta["queue_entry"] = {k: v for k, v in e.items() if k != "history"}
    _dump(meta, sdir / "meta.json")
    fdir = sdir / "files"
    if fdir.exists():
        shutil.rmtree(fdir)
    views = []
    vdir = sdir / "view"
    if vdir.exists():
        shutil.rmtree(vdir)
    for n, f in enumerate(files, 1):
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in f["name"]) or f"file{n}"
        dest = client.download(f["download_url"], fdir / f"{n:02d}_{safe}")
        views += _make_views(dest, vdir)
    table = checks.render_table(site_json, title=f"PORTAL EXTRACTION  statement #{sid}")
    (sdir / "extraction.txt").write_text(table, encoding="utf-8")
    san = checks.sanity(site_json, run.data.get("month_key"))
    _dump(san, sdir / "site_sanity.json")
    kinds = sorted({i["kind"] for i in san["issues"]})
    run.update(sid, site_sanity=(f"{len(san['issues'])} issue(s): {', '.join(kinds)}" if kinds else "clean"),
               portal_validation=meta.get("validation"), fetched_at=now())
    if quiet:
        return site_json
    print(f"\nSaved to {sdir}")
    print(f"  originals : {[p.name for p in _source_files(sdir)]}")
    print(f"  views     : {[p.name for p in views]}")
    print(f"  portal validation badge: {meta.get('validation')} {meta.get('validation_counts')}")
    print(f"  sanity    : {run.get(sid)['site_sanity']}")
    for i in san["issues"][:15]:
        print(f"     - {i}")
    print("\n" + table)
    print(f"\nNext: read the views, write {sdir / 'truth.json'}, then run: check {sid}")
    return site_json


def cmd_autotruth(a):
    run = _open_run(a.run)
    sdir = run.statement_dir(a.id)
    pdfs = [p for p in _source_files(sdir) if p.suffix.lower() == ".pdf"]
    if not pdfs:
        raise SystemExit("autotruth only works for PDFs with a text layer / OCR. Read images visually.")
    from qa.ground_truth import build_ground_truth
    gt = build_ground_truth(str(pdfs[0]), pdfs[0].name)
    draft = {
        "source": f"pdf_text:{gt.get('source')}",
        "readable": True,
        "confidence": gt.get("confidence"),
        "columns_printed": gt.get("present_fields") or [],
        "line_items": gt.get("line_items") or [],
        "totals": {},
        "notes": "AUTO DRAFT - verify every row against the page image, add printed totals, then save as truth.json. "
                 + "; ".join(map(str, gt.get("notes") or [])),
    }
    _dump(draft, sdir / "truth.draft.json")
    print(f"Draft with {len(draft['line_items'])} rows (confidence={gt.get('confidence')}) -> {sdir / 'truth.draft.json'}")
    print("Verify it against the page image before saving as truth.json.")


def _report(res: dict, label: str) -> None:
    print(f"[{label}] {res.get('summary') or res.get('status')}")
    for m in res.get("missing_rows", [])[:20]:
        print(f"   MISSING  {m}")
    for m in res.get("extra_rows", [])[:20]:
        print(f"   EXTRA    {m}")
    for m in [x for x in res.get("mismatches", []) if x.get("kind") != "unavailable_field_not_null"][:40]:
        print(f"   CELL     {m.get('product')}: {m.get('field')} truth={m.get('expected')} got={m.get('actual')}")
    for m in res.get("totals_mismatches", []):
        print(f"   TOTAL    {m}")
    for m in res.get("unavailable_fields", {}).items():
        print(f"   UNPRINTED-NOT-NULL {m}")
    for m in res.get("truth_warnings", []):
        print(f"   TRUTH?   {m}")
    for m in res.get("ocr_review", [])[:10]:
        print(f"   REVIEW   {m}")


def _truth(sdir: Path, path: str = "") -> dict:
    p = Path(path) if path else sdir / "truth.json"
    if not p.exists():
        raise SystemExit(f"{p} not found. Read the document and write truth.json first.")
    return _load(p)


def cmd_check(a):
    run = _open_run(a.run)
    sdir = run.statement_dir(a.id)
    truth = _truth(sdir, a.truth)
    site = _load(sdir / "site.json")
    res = checks.compare_truth(truth, site)
    _dump(res, sdir / "check_site.json")
    _report(res, "portal vs truth")
    fields = {"truth_result": res.get("summary") or res["status"]}
    current = run.get(a.id)["status"]
    if not a.no_mark and current not in CHECKABLE:
        print(f"(status stays {current}: check only re-marks {', '.join(CHECKABLE)}; "
              f"use 'mark' to change it deliberately)")
    elif not a.no_mark:
        if res["status"] == "PASS":
            fields["status"] = "PASS"
        elif res["status"] == "FAIL":
            fields["status"] = "FAIL"
        elif res["status"] == "UNREADABLE":
            fields["status"] = "REVIEW"
            fields["note"] = "Marked unreadable in truth.json - consider propose-delete."
        else:
            fields["status"] = "REVIEW"
    run.update(a.id, **fields)
    print(f"-> status {run.get(a.id)['status']}  (tracker updated)")


def cmd_local(a):
    import requests
    from audit.postman_check import endpoint_for
    run = _open_run(a.run)
    sdir = run.statement_dir(a.id)
    files = [Path(p) for p in a.files] if a.files else _source_files(sdir)
    if not files:
        raise SystemExit("No source files - run fetch first.")
    url = settings().local_api + endpoint_for(files)
    handles = [open(f, "rb") for f in files]
    try:
        if url.endswith("-multi"):
            payload = [("files[]", (f.name, h)) for f, h in zip(files, handles)]
            r = requests.post(url, files=payload, data={"is_multi_page": "true"}, timeout=1200,
                              headers={"X-Request-ID": f"audit-{a.id}"})
        else:
            r = requests.post(url, files={"file": (files[0].name, handles[0])}, timeout=1200,
                              headers={"X-Request-ID": f"audit-{a.id}"})
    except requests.ConnectionError:
        raise SystemExit(f"Local API not reachable at {settings().local_api}. Start it: python app.py "
                         f"(or uvicorn app:app --port 8001).")
    finally:
        for h in handles:
            h.close()
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:2000]}
    _dump(body, sdir / "local.json")
    print(f"POST {url} -> HTTP {r.status_code}")
    if r.status_code != 200:
        print(json.dumps(body, indent=1)[:2000])
        run.update(a.id, local_result=f"HTTP {r.status_code}")
        return
    (sdir / "local_extraction.txt").write_text(checks.render_table(body, "LOCAL EXTRACTION"), encoding="utf-8")
    print(checks.render_table(body, "LOCAL EXTRACTION"))
    tp = sdir / "truth.json"
    if tp.exists():
        res = checks.compare_truth(_load(tp), body)
        _dump(res, sdir / "check_local.json")
        _report(res, "local vs truth")
        run.update(a.id, local_result=res.get("summary") or res["status"])
    else:
        run.update(a.id, local_result="no truth.json")


def cmd_postman(a):
    from audit.postman_check import run_postman
    run = _open_run(a.run)
    sdir = run.statement_dir(a.id)
    files = _source_files(sdir)
    if not files:
        raise SystemExit("No source files - run fetch first.")
    truth = _truth(sdir)
    if truth.get("readable") is False or not truth.get("line_items"):
        raise SystemExit("truth.json has no readable line_items - Postman would assert nothing. "
                         "Write a full truth first (or propose-delete an unreadable upload).")
    res = run_postman(a.id, files, truth, settings().local_api, sdir / "postman")
    print(json.dumps(res, indent=1))
    fields = {"postman_result": "PASS" if res.get("ok") else f"FAIL (exit {res.get('exit_code')})"}
    if res.get("ok") and run.get(a.id)["status"] in ("FAIL", "REVIEW", "REPROCESS_FAIL"):
        fields["status"] = "FIXED_LOCAL"
        if a.note:
            fields["note"] = a.note
    run.update(a.id, **fields)
    print(f"-> status {run.get(a.id)['status']}")


def cmd_mark(a):
    run = _open_run(a.run)
    e = run.update(a.id, status=a.status.upper(), note=a.note or run.get(a.id).get("note", ""))
    print(f"#{a.id} -> {e['status']}")


def cmd_propose_delete(a):
    run = _open_run(a.run)
    if a.reason == "other" and not a.text:
        raise SystemExit("--text is required with --reason other")
    run.update(a.id, status="DELETE_PROPOSED", delete_reason_code=a.reason, delete_reason=a.text or "",
               delete_proposed_at=now(), note=a.text or a.reason)
    print(f"#{a.id} marked DELETE_PROPOSED ({a.reason}). Nothing deleted yet - run: delete --apply --yes")


def cmd_delete(a):
    run = _open_run(a.run)
    targets = [e for e in run.ordered() if e["status"] == "DELETE_PROPOSED"]
    if a.ids:
        want = set(a.ids)
        targets = [e for e in targets if e["id"] in want]
    if not targets:
        print("No DELETE_PROPOSED statements.")
        return
    print(f"{len(targets)} statement(s) proposed for deletion:")
    for e in targets:
        print(f"  #{e['id']}  {e.get('stockist')}  file={e.get('file')}  reason={e.get('delete_reason_code')} "
              f"{e.get('delete_reason') or ''}")
    if not (a.apply and a.yes):
        print("\nDry run. Re-run with --apply --yes to delete these on the LIVE portal.")
        return
    client = _client()
    for e in targets:
        resp = client.delete(e["id"], e["delete_reason_code"], e.get("delete_reason") or "")
        rec = {k: e.get(k) for k in ("id", "zm", "rm", "team", "stockist", "stockist_code", "file", "uploader")}
        rec.update(reason_code=e["delete_reason_code"], reason=e.get("delete_reason"),
                   proposed_at=e.get("delete_proposed_at"), deleted_at=now(), response=resp)
        if resp.get("ok"):
            run.add_deleted(rec)
            run.update(e["id"], status="DELETED", deleted_at=now())
            print(f"  deleted #{e['id']}  {resp}")
        else:
            print(f"  FAILED #{e['id']}  {resp}  (left as DELETE_PROPOSED)")


def cmd_reprocess(a):
    run = _open_run(a.run)
    if a.ids:
        targets = [run.get(i) for i in a.ids]
        bad = [e for e in targets if e["status"] not in REPROCESS_READY]
        if bad and not a.force:
            raise SystemExit("Refusing: these are not FIXED_LOCAL/REPROCESS_FAIL: "
                             + ", ".join(f"#{e['id']}={e['status']}" for e in bad)
                             + ". Add --force if you really mean it.")
    elif a.all_fixed:
        targets = [e for e in run.ordered() if e["status"] == "FIXED_LOCAL"]
    else:
        targets = [e for e in run.ordered() if e["status"] in REPROCESS_READY]
    if not targets:
        print("Nothing to reprocess.")
        return
    print(f"{len(targets)} statement(s): " + ", ".join(str(e["id"]) for e in targets))
    if not a.yes:
        print("Dry run. Re-run with --yes to reprocess on the LIVE portal (deploy your fix first).")
        return
    client = _client()
    for e in targets:
        sid = e["id"]
        print(f"\n#{sid} reprocessing ...", flush=True)
        st = client.reprocess(sid, wait=True)
        print(f"   portal: http={st.get('http_status')} status={st.get('status')} {st.get('message', '')}")
        finished = st.get("status") == "completed" or (
            st.get("success") and st.get("redirect") and not st.get("async"))
        if not finished:
            run.update(sid, reprocess_attempt=f"{now()} not completed: {st.get('status') or st.get('http_status')} "
                                              f"{str(st.get('message') or st.get('raw') or '')[:120]}")
            print("   reprocess did not complete - status left unchanged.")
            continue
        sdir = run.statement_dir(sid)
        site = client.statement_json(sid)
        old = sdir / "site.json"
        if old.exists():
            shutil.copy2(old, sdir / "site_before_reprocess.json")
        _dump(site, old)
        tp = sdir / "truth.json"
        if tp.exists():
            res = checks.compare_truth(_load(tp), site)
            _dump(res, sdir / "check_after_reprocess.json")
            _report(res, "portal after reprocess vs truth")
            new = "REPROCESSED_PASS" if res["status"] == "PASS" else "REPROCESS_FAIL"
            run.update(sid, status=new, truth_result=res.get("summary"), reprocessed_at=now())
        else:
            run.update(sid, reprocessed_at=now(), note=(e.get("note") or "") + " | reprocessed, no truth.json")


def _gap_url() -> str:
    import os
    return os.getenv("GS_GAP_EXPLORER_URL",
                     f"{settings().base_url}/storage/exports/book4-oct-insights").rstrip("/")


def _apply_gap(run: Run) -> int:
    from audit.sweep import gap_by_statement
    gaps = gap_by_statement(_gap_url())
    with run._lock:
        run.reload()
        n = 0
        for key, e in run.data["statements"].items():
            g = gaps.get(int(key))
            if g:
                e.update(g)
                n += 1
        run.save()
    return n


def cmd_gap(a):
    run = _open_run(a.run)
    n = _apply_gap(run)
    rows = sorted(run.ordered(), key=lambda e: -abs(e.get("gap") or 0))
    print(f"gap data attached to {n} statements. Largest |gap|:")
    for e in rows[:a.top]:
        print(f"  #{e['id']:>6} gap={e.get('gap') or 0:>14,.2f} prim={e.get('primary_value') or 0:>12,.2f} "
              f"sec={e.get('secondary_value') or 0:>14,.2f} {e['status']:8} {str(e.get('stockist'))[:34]}")


def cmd_sweep(a):
    from audit.sweep import sweep
    run = _open_run(a.run)
    if not a.no_gap:
        try:
            _apply_gap(run)
        except Exception as exc:  # slow/broken insights host: keep stored gaps
            print(f"gap refresh unavailable, using stored gaps: {exc!r}"[:200])
    q = a.zm.upper()
    targets = [e for e in run.ordered() if e["status"] == "PENDING" and q in str(e.get("zm", "")).upper()]
    if a.rm:
        targets = [e for e in targets if a.rm.upper() in str(e.get("rm", "")).upper()]
    if a.teams:
        want = [t.strip().upper() for t in a.teams.split(",") if t.strip()]
        targets = [e for e in targets if any(w in str(e.get("team", "")).upper() for w in want)]
    tg = {}
    if not a.no_gap:
        from audit.sweep import team_gaps
        try:
            tg = team_gaps(_gap_url())
        except Exception as exc:
            print(f"team gap unavailable: {exc!r}")
    if tg:
        # Primary is booked per team: biggest TEAM gap first, then stockist gap.
        targets.sort(key=lambda e: (-abs((tg.get(e.get("team")) or {}).get("team_gap") or 0),
                                    -abs(e.get("gap") or 0)))
        if a.top_teams:
            ranked = sorted({e.get("team") for e in targets},
                            key=lambda t: -abs((tg.get(t) or {}).get("team_gap") or 0))[:a.top_teams]
            for t in ranked:
                print(f"  team {t:<40} gap={(tg.get(t) or {}).get('team_gap') or 0:>14,.0f}")
            targets = [e for e in targets if e.get("team") in set(ranked)]
    else:
        targets.sort(key=lambda e: -abs(e.get("gap") or 0))
    if a.limit:
        targets = targets[:a.limit]
    zms = sorted({e["zm"] for e in targets})
    print(f"{len(targets)} PENDING statement(s) in {zms or a.zm}, largest |gap| first.")
    if not a.yes:
        print("Dry run. Add --yes to REPROCESS them on the live portal and auto-check.")
        return
    sweep(run, _client, _fetch, targets, workers=a.workers)
    run.reload()
    print("  ".join(f"{k}={v}" for k, v in run.counts().items() if v))


def cmd_recheck(a):
    """Re-score REVIEW rows from the stored site.json with the current auto rules (no portal calls)."""
    from audit.sweep import auto_verdict
    run = _open_run(a.run)
    q = (a.zm or "").upper()
    rows = [e for e in run.ordered() if e["status"] == "REVIEW" and q in str(e.get("zm", "")).upper()]
    passed = 0
    run.defer_excel = True
    for e in rows:
        sp = run.statement_dir(e["id"]) / "site.json"
        if not sp.exists():
            continue
        v = auto_verdict(_load(sp), run.data.get("month_key"), stockist_name=e.get("stockist", ""),
                          agm_name=run.data.get("agm", ""))
        stage = "after reprocess" if e.get("reprocessed_at") else "stored extraction"
        if v["pass"]:
            run.update(e["id"], status="PASS", note=f"{v['basis']} ({stage})", truth_result="auto")
            passed += 1
        else:
            run.update(e["id"], note=f"{stage}: " + ", ".join(v["flags"] or ["not auto-verifiable"]))
    run.defer_excel = False
    run.save()
    print(f"rechecked {len(rows)} REVIEW rows -> {passed} now PASS")


def cmd_localsweep(a):
    """Run REVIEW statements through the LOCAL extractor and auto-check the result.
    Local pass -> FIXED_LOCAL (current code already right; needs deploy). No portal writes."""
    import requests
    from audit.postman_check import endpoint_for
    from audit.sweep import auto_verdict
    run = _open_run(a.run)
    q = (a.zm or "").upper()
    kinds = set(a.kind.split(",")) if a.kind else None
    rows = [e for e in run.ordered() if e["status"] == "REVIEW" and q in str(e.get("zm", "")).upper()
            and (kinds is None or e.get("kind") in kinds)]
    rows.sort(key=lambda e: -abs(e.get("gap") or 0))
    if a.limit:
        rows = rows[:a.limit]
    print(f"{len(rows)} REVIEW statement(s) -> local extractor")
    run.defer_excel = True
    fixed = 0
    for n, e in enumerate(rows, 1):
        sdir = run.statement_dir(e["id"])
        files = _source_files(sdir)
        if not files:
            print(f"[{n}] #{e['id']} no source files")
            continue
        url = settings().local_api + endpoint_for(files)
        handles = [open(f, "rb") for f in files]
        try:
            if url.endswith("-multi"):
                r = requests.post(url, files=[("files[]", (f.name, h)) for f, h in zip(files, handles)],
                                  data={"is_multi_page": "true"}, timeout=1200)
            else:
                r = requests.post(url, files={"file": (files[0].name, handles[0])}, timeout=1200)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text[:500]}
        except Exception as exc:
            print(f"[{n}] #{e['id']} local error {exc!r}"[:160])
            continue
        finally:
            for h in handles:
                h.close()
        _dump(body, sdir / "local.json")
        if r.status_code != 200:
            run.update(e["id"], local_result=f"HTTP {r.status_code}")
            print(f"[{n}] #{e['id']} HTTP {r.status_code}")
            continue
        v = auto_verdict(body, run.data.get("month_key"), stockist_name=e.get("stockist", ""),
                          agm_name=run.data.get("agm", ""))
        if v["pass"]:
            fixed += 1
            run.update(e["id"], status="FIXED_LOCAL", local_result="auto PASS",
                       note=f"current local code passes ({v['basis']}); live needs deploy"
                            + (" + RE-UPLOAD" if "NOT reprocessable" in (e.get("note") or "") else " + reprocess"))
            print(f"[{n}] #{e['id']} LOCAL PASS  {e.get('stockist')}")
        else:
            run.update(e["id"], local_result="local flags: " + ", ".join(v["flags"] or ["not auto-verifiable"]))
            print(f"[{n}] #{e['id']} still {v['flags']}  {e.get('stockist')}")
    run.defer_excel = False
    run.save()
    print(f"local pass: {fixed}/{len(rows)}")


def cmd_exceltruth(a):
    """Spreadsheet uploads: truth from the sheet's own headers; grade portal + local."""
    from audit.excel_truth import build_excel_truth
    run = _open_run(a.run)
    q = (a.zm or "").upper()
    rows = [e for e in run.ordered() if e["status"] in ("REVIEW", "FAIL") and e.get("kind") == "excel_csv"
            and q in str(e.get("zm", "")).upper()]
    run.defer_excel = True
    tally = {}
    for e in rows:
        sdir = run.statement_dir(e["id"])
        txts = sorted((sdir / "view").glob("*.txt")) if (sdir / "view").exists() else []
        truth = build_excel_truth(txts[0].read_text(encoding="utf-8")) if txts else None
        if not truth or not truth["line_items"]:
            tally["no_header"] = tally.get("no_header", 0) + 1
            run.update(e["id"], truth_result="excel: header not recognised - read manually")
            continue
        tp = sdir / "truth.json"
        if not tp.exists() or _load(tp).get("source") == "excel_auto":
            _dump(truth, tp)
        res = {}
        for lab in ("site", "local"):
            jp = sdir / f"{lab}.json"
            if jp.exists():
                res[lab] = checks.compare_truth(truth, _load(jp))
                _dump(res[lab], sdir / f"check_{lab}.json")
        site, local = res.get("site", {}), res.get("local", {})
        n_ext = site.get("extracted_rows") or local.get("extracted_rows") or 0
        if site.get("status") == "PASS":
            verdict, fields = "PASS", {"status": "PASS", "note": "excel truth: portal matches sheet"}
        elif local.get("status") == "PASS":
            how = " + RE-UPLOAD" if "NOT reprocessable" in (e.get("note") or "") else " + reprocess"
            verdict, fields = "FIXED_LOCAL", {"status": "FIXED_LOCAL",
                                              "note": "excel truth: current local code matches sheet; live needs deploy" + how}
        elif len(truth["line_items"]) > 2 * max(n_ext, 1):
            verdict, fields = "REVIEW", {"note": f"sheet has {len(truth['line_items'])} rows vs {n_ext} extracted "
                                                 f"(other companies on sheet?) - check manually"}
        else:
            verdict, fields = "FAIL", {"status": "FAIL", "note": "excel truth: portal + local both differ from sheet"}
        fields["truth_result"] = f"site: {site.get('summary', '-')} || local: {local.get('summary', '-')}"
        run.update(e["id"], **fields)
        tally[verdict] = tally.get(verdict, 0) + 1
        if verdict == "FAIL":
            print(f"#{e['id']} FAIL  {e.get('stockist')}\n    site : {site.get('summary')}\n    local: {local.get('summary')}")
    run.defer_excel = False
    run.save()
    print(tally)


def _post_local(files):
    import requests
    from audit.postman_check import endpoint_for
    url = settings().local_api + endpoint_for(files)
    handles = [open(f, "rb") for f in files]
    try:
        if url.endswith("-multi"):
            r = requests.post(url, files=[("files[]", (f.name, h)) for f, h in zip(files, handles)],
                              data={"is_multi_page": "true"}, timeout=1200)
        else:
            r = requests.post(url, files={"file": (files[0].name, handles[0])}, timeout=1200)
    finally:
        for h in handles:
            h.close()
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else {})


def cmd_pdftruth(a):
    """Text PDFs: truth from qa.ground_truth (independent PDF word reader); grade portal + local."""
    from qa.ground_truth import build_ground_truth
    run = _open_run(a.run)
    q = (a.zm or "").upper()
    rows = [e for e in run.ordered() if e["status"] == "REVIEW" and e.get("kind") == "pdf"
            and q in str(e.get("zm", "")).upper()]
    rows.sort(key=lambda e: -abs(e.get("gap") or 0))
    run.defer_excel = True
    tally = {}
    for n, e in enumerate(rows, 1):
        sdir = run.statement_dir(e["id"])
        pdfs = [f for f in _source_files(sdir) if f.suffix.lower() == ".pdf"]
        if not pdfs:
            continue
        try:
            gt = build_ground_truth(str(pdfs[0]), pdfs[0].name)
        except Exception as exc:
            print(f"[{n}] #{e['id']} ground truth error {exc!r}"[:150])
            continue
        conf = gt.get("confidence") or "low"
        if conf == "low" or not gt.get("line_items"):
            tally["low_confidence"] = tally.get("low_confidence", 0) + 1
            run.update(e["id"], truth_result=f"pdf text truth low confidence ({len(gt.get('line_items') or [])} rows) - read manually")
            print(f"[{n}] #{e['id']} low-confidence PDF read - stays REVIEW")
            continue
        truth = {"source": f"pdf_text:{gt.get('source')}", "readable": True, "confidence": conf,
                 "columns_printed": [f for f in (gt.get("present_fields") or [])
                                     if f in ("opening_qty", "receipts_qty", "sales_qty", "sales_value",
                                              "closing_qty", "closing_value")],
                 "line_items": gt["line_items"], "totals": {}, "formula": gt.get("formula"),
                 "partial": bool(gt.get("partial")), "notes": "auto from PDF text (qa.ground_truth)"}
        tp = sdir / "truth.json"
        if not tp.exists() or str(_load(tp).get("source", "")).startswith("pdf_text"):
            _dump(truth, tp)
        else:
            truth = _load(tp)
        site = checks.compare_truth(truth, _load(sdir / "site.json"))
        _dump(site, sdir / "check_site.json")
        if site["status"] == "PASS":
            verdict, fields = "PASS", {"status": "PASS", "note": f"pdf text truth ({conf}): portal matches"}
        else:
            code, body = _post_local(pdfs[:1])
            local = checks.compare_truth(truth, body) if code == 200 else {"status": f"HTTP {code}", "summary": f"HTTP {code}"}
            if code == 200:
                _dump(body, sdir / "local.json")
                _dump(local, sdir / "check_local.json")
            if local["status"] == "PASS":
                how = " + RE-UPLOAD" if "NOT reprocessable" in (e.get("note") or "") else " + reprocess"
                verdict, fields = "FIXED_LOCAL", {"status": "FIXED_LOCAL",
                                                  "note": f"pdf text truth ({conf}): local matches; live needs deploy" + how}
            elif site["status"] == "REVIEW" or local["status"] == "REVIEW":
                verdict, fields = "REVIEW", {"note": "pdf text truth: ambiguous names - check manually"}
            else:
                verdict, fields = "FAIL", {"status": "FAIL", "note": f"pdf text truth ({conf}): portal + local differ"}
            fields["local_result"] = local.get("summary", local["status"])
        fields["truth_result"] = site.get("summary", site["status"])
        run.update(e["id"], **fields)
        tally[verdict] = tally.get(verdict, 0) + 1
        print(f"[{n}] #{e['id']} {verdict}  {e.get('stockist')}  | site: {site.get('summary')}"[:220])
    run.defer_excel = False
    run.save()
    print(tally)


def cmd_export(a):
    run = _open_run(a.run)
    print(run.export_excel())


# --------------------------------------------------------------------- main
def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", default="", help="run folder name under audit_runs/ (default: current)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("agms", help="list AGMs (optionally per division)")
    s.add_argument("--division", default="")
    s.set_defaults(fn=cmd_agms)

    s = sub.add_parser("queue", help="build/refresh the run for month+division+AGM")
    s.add_argument("--month", required=True)
    s.add_argument("--division", required=True)
    s.add_argument("--agm", required=True)
    s.set_defaults(fn=cmd_queue)

    s = sub.add_parser("use", help="switch current run")
    s.add_argument("run_name")
    s.set_defaults(fn=lambda a: cmd_use(argparse.Namespace(run=a.run_name)))

    s = sub.add_parser("status", help="progress counts and next statement")
    s.add_argument("--list", nargs="?", const="all", default="", help="list rows (optionally one status)")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("next", help="show + fetch the next PENDING statement")
    s.add_argument("--no-fetch", action="store_true")
    s.add_argument("--skip-duplicates", action="store_true")
    s.set_defaults(fn=cmd_next)

    for name, fn, hlp in (("fetch", cmd_fetch, "download portal JSON + original files"),
                          ("autotruth", cmd_autotruth, "draft truth from PDF text (verify it!)")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("id", type=int)
        s.set_defaults(fn=fn)

    s = sub.add_parser("check", help="compare truth.json with the portal extraction; marks PASS/FAIL")
    s.add_argument("id", type=int)
    s.add_argument("--truth", default="")
    s.add_argument("--no-mark", action="store_true")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("local", help="POST originals to the local API and compare with truth.json")
    s.add_argument("id", type=int)
    s.add_argument("--files", nargs="*")
    s.set_defaults(fn=cmd_local)

    s = sub.add_parser("postman", help="Postman CLI run against the local API with truth assertions")
    s.add_argument("id", type=int)
    s.add_argument("--note", default="", help="fix description (stored when it passes)")
    s.set_defaults(fn=cmd_postman)

    s = sub.add_parser("mark", help="set status manually")
    s.add_argument("id", type=int)
    s.add_argument("status")
    s.add_argument("--note", default="")
    s.set_defaults(fn=cmd_mark)

    s = sub.add_parser("propose-delete", help="flag a bad upload for deletion (nothing deleted yet)")
    s.add_argument("id", type=int)
    s.add_argument("--reason", required=True, choices=DELETE_REASONS)
    s.add_argument("--text", default="", help="details (required for --reason other)")
    s.set_defaults(fn=cmd_propose_delete)

    s = sub.add_parser("delete", help="delete DELETE_PROPOSED statements on the portal")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--apply", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_delete)

    s = sub.add_parser("reprocess", help="reprocess on the portal (after deploy) and re-check")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--all-fixed", action="store_true", help="only FIXED_LOCAL rows")
    s.add_argument("--force", action="store_true", help="allow explicit ids in any status")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_reprocess)

    s = sub.add_parser("gap", help="attach primary/secondary gap (book4 insights) and list largest")
    s.add_argument("--top", type=int, default=25)
    s.set_defaults(fn=cmd_gap)

    s = sub.add_parser("sweep", help="reprocess-first sweep of one ZM (auto PASS or REVIEW)")
    s.add_argument("--zm", required=True, help="part of the ZM name, e.g. 'CHANDRA BHUSHAN'")
    s.add_argument("--rm", default="")
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--workers", type=int, default=2)
    s.add_argument("--no-gap", action="store_true")
    s.add_argument("--top-teams", type=int, default=0,
                   help="only the N teams with the largest primary-secondary gap")
    s.add_argument("--teams", default="", help="comma list of team name parts (works without the gap cube)")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_sweep)

    s = sub.add_parser("recheck", help="re-score REVIEW rows offline with current auto rules")
    s.add_argument("--zm", default="")
    s.set_defaults(fn=cmd_recheck)

    s = sub.add_parser("localsweep", help="run REVIEW rows through the local extractor + auto-check")
    s.add_argument("--zm", default="")
    s.add_argument("--kind", default="", help="e.g. excel_csv or excel_csv,pdf")
    s.add_argument("--limit", type=int, default=0)
    s.set_defaults(fn=cmd_localsweep)

    s = sub.add_parser("exceltruth", help="spreadsheet uploads: auto truth from sheet headers, grade portal+local")
    s.add_argument("--zm", default="")
    s.set_defaults(fn=cmd_exceltruth)

    s = sub.add_parser("pdftruth", help="text PDFs: auto truth from PDF words, grade portal+local")
    s.add_argument("--zm", default="")
    s.set_defaults(fn=cmd_pdftruth)

    s = sub.add_parser("export", help="rewrite tracker.xlsx")
    s.set_defaults(fn=cmd_export)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()

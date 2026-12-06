import os, json, logging
from pathlib import Path
from dotenv import load_dotenv

load_dotenv("tests/.env")
os.environ["PATH"] = r"C:\Program Files\Tesseract-OCR;" + os.environ.get("PATH", "")
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("google_genai").setLevel(logging.ERROR)

import importlib
import services.stock_direct_vision as sdv
import services.stock_multipage as sm
import services.sales_statement_extractor as sse

importlib.reload(sdv)
importlib.reload(sse)
importlib.reload(sm)

pages = []
for p in [
    r"C:\Users\Prerana Bhalerao\Downloads\page_1 (1).jpg",
    r"C:\Users\Prerana Bhalerao\Downloads\page_3 (1).jpg",
    r"C:\Users\Prerana Bhalerao\Downloads\page_4.jpg",
]:
    path = Path(p)
    pages.append((path.name, path.read_bytes()))

r = sm.extract_multipage_image_stock_statement(pages, request_id="fix_check")
items = r.get("line_items") or []
extra = (r.get("totals") or {}).get("extra") or {}
print("METHOD", extra.get("extraction_method"))
print("ITEMS", len(items))
print("COMPANY", r.get("company_name"))
print("STOCKIST", r.get("stockist_name"))
print(
    "TOTAL_SV",
    (r.get("totals") or {}).get("sales_value"),
    "TOTAL_CV",
    (r.get("totals") or {}).get("closing_value"),
    "src_sv",
    extra.get("sales_value_source"),
    "src_cv",
    extra.get("closing_value_source"),
)
print(
    "PAGES",
    [
        (p.get("page_number"), p.get("line_item_count"), p.get("extraction_method"))
        for p in (r.get("page_results") or [])
    ],
)

truth = {
    "ARJUNA TAB 60S": dict(op=24, rc=0, sq=14, cl=10, sv=3466.68, cv=2476.2),
    "BONNISAN DROPS": dict(op=119, rc=95, sq=121, cl=78, sv=9033.86, cv=5823.48),
    "BONNISAN LIQ 100ML": dict(op=157, rc=0, sq=131, cl=26, sv=8881.8, cv=1762.8),
    "BONNISAN LIQUID 200ML": dict(op=35, rc=84, sq=52, cl=68, sv=5931.86, cv=7771.04),
    "CYSTONE TABS": dict(op=210, rc=297, sq=268, cl=206, sv=49582.72, cv=38138.84),
    "EVECARE CAPS 30S": dict(op=96, rc=0, sq=36, cl=62, sv=6665.04, cv=11478.68),
    "EVECARE SYRUP": dict(op=128, rc=84, sq=130, cl=56, sv=21294.0, cv=9172.8),
    "SEPTILIN SYRUP": dict(op=79, rc=56, sq=63, cl=32, sv=10799.46, cv=5485.44),
    "SEPTILIN TABS": dict(op=104, rc=0, sq=86, cl=18, sv=16838.8, cv=3524.4),
    "SHATAVARI TAB 60S": dict(op=22, rc=60, sq=25, cl=57, sv=5714.5, cv=13029.06),
    "SHUDDHA GUGGULU": dict(op=55, rc=0, sq=2, cl=53, sv=571.44, cv=15143.16),
    "SPEMAN TAB": dict(op=79, rc=0, sq=21, cl=53, sv=3968.16, cv=10014.88),
    "STYPLON TABS": dict(op=29, rc=50, sq=25, cl=54, sv=3200.0, cv=6912.0),
    "V-GEL 30GM": dict(op=12, rc=25, sq=11, cl=27, sv=1215.28, cv=2961.76),
}


def find(key):
    ku = key.upper()
    hits = []
    for it in items:
        n = (it.get("product_name") or "").upper()
        if ku in n:
            hits.append(it)
    if not hits:
        for it in items:
            n = (it.get("product_name") or "").upper()
            if all(tok in n for tok in ku.split()[:2]):
                hits.append(it)
    if not hits:
        return None
    # Prefer exact-ish longest match
    hits.sort(key=lambda it: len(it.get("product_name") or ""), reverse=True)
    return hits[0]


ok = bad = miss = 0
print("--- ROW CHECK ---")
for key, t in truth.items():
    it = find(key)
    if not it:
        print("MISSING", key)
        miss += 1
        continue
    got = dict(
        op=it.get("opening_qty"),
        rc=it.get("receipts_qty"),
        sq=it.get("sales_qty"),
        cl=it.get("closing_qty"),
        sv=it.get("sales_value"),
        cv=it.get("closing_value"),
    )
    errs = []
    for f in ("op", "rc", "sq", "cl", "sv", "cv"):
        g = got.get(f)
        try:
            gf = float(g if g is not None else 0)
            tf = float(t[f])
        except Exception:
            errs.append(f)
            continue
        if abs(gf - tf) > 0.51:
            errs.append(f"{f}:{gf}!={tf}")
    if errs:
        bad += 1
        print("BAD", it.get("product_name"), errs)
    else:
        ok += 1
        print("OK ", it.get("product_name"))

print("SUMMARY ok", ok, "bad", bad, "missing", miss, "total_items", len(items))
print("PRINTED_TOTAL S.Val=321247.52 Cl.Val=313133.42")
Path("_ak_fix_check.json").write_text(
    json.dumps(
        {
            "totals": r.get("totals"),
            "item_count": len(items),
            "line_items": items,
            "page_results": [
                {
                    "page": p.get("page_number"),
                    "n": p.get("line_item_count"),
                    "method": p.get("extraction_method"),
                }
                for p in (r.get("page_results") or [])
            ],
        },
        indent=2,
        default=str,
    ),
    encoding="utf-8",
)

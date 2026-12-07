from pathlib import Path
import json
import time

from services.sales_statement_extractor import extract_sales_statement

p = Path(r"C:\Users\Prerana Bhalerao\Downloads\mahalaxmi sept.pdf")
t0 = time.time()
r = extract_sales_statement(p.read_bytes(), p.name)
print("elapsed", round(time.time() - t0, 1))
Path("_mahalaxmi_out.json").write_text(
    json.dumps(r, indent=2, default=str), encoding="utf-8"
)
items = r.get("line_items") or []
print("n", len(items))
ex = ((r.get("totals") or {}).get("extra") or {})
print(
    "fail",
    ex.get("stock_identity_fail_count"),
    "ms_fail",
    ex.get("main_stock_identity_fails"),
)
print("valid", (ex.get("shadow_row_classification") or {}).get("valid_ratio"))
print(
    "sv",
    (r.get("totals") or {}).get("stock_validation") or ex.get("stock_validation"),
)
for it in items:
    nm = str(it.get("product_name") or "")
    if any(
        x in nm.upper()
        for x in (
            "HIORA",
            "LIV",
            "CYSTONE",
            "MENTAT",
            "PLATENZA",
            "RENALKA",
            "SPEMAN",
            "BRESOL",
        )
    ):
        print(
            f"{nm:35} pack={str(it.get('packing')):8} "
            f"o={it.get('opening_qty')} r={it.get('receipts_qty')} "
            f"s={it.get('sales_qty')} c={it.get('closing_qty')} "
            f"cv={it.get('closing_value')}"
        )
fails = []
for it in items:
    o = float(it.get("opening_qty") or 0)
    rq = float(it.get("receipts_qty") or 0)
    s = float(it.get("sales_qty") or 0)
    c = float(it.get("closing_qty") or 0)
    if abs(o + rq - s - c) > 0.51:
        fails.append(it.get("product_name"))
print("identity_fails", fails)
print("all_names:")
for it in items:
    print(" ", it.get("product_name"), "|", it.get("packing"))

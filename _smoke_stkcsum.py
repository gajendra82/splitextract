"""Fast smoke: native group_qty_value only (no Gemini)."""
from pathlib import Path
import json

from services.stock_header_resolver import parse_number
from services.stock_native_resolver import parse_grouped_qty_value_pdf

for raw in [
    "(-)232",
    "(-)2,232.83",
    "1,344 NOs",
    "559 NOs",
    "(-)232 NOs",
    "3,06,074.21",
]:
    print("parse", repr(raw), "->", parse_number(raw))

pdf = Path(r"C:\Users\Prerana Bhalerao\Downloads\StkCSum-7.pdf")
r = parse_grouped_qty_value_pdf(pdf.read_bytes(), pdf.name)
assert r is not None
print("method", (r.get("totals") or {}).get("extra", {}).get("extraction_method"))
print(
    "meta",
    r.get("stockist_name"),
    "|",
    r.get("stockist_address"),
    "|",
    r.get("company_name"),
    "|",
    r.get("period_from"),
    r.get("period_to"),
    "|",
    r.get("report_title"),
)
tot = r.get("totals") or {}
print(
    "totals",
    {k: tot.get(k) for k in [
        "opening_qty",
        "opening_value",
        "receipts_qty",
        "receipts_value",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    ]},
)
print("total_row_source", (tot.get("extra") or {}).get("total_row_source"))
print("items", len(r.get("line_items") or []))
watch = (
    "CARRIED",
    "BROUGHT",
    "COLD BALM",
    "KARELA",
    "NEEM",
    "OSTEGO",
    "PILEX",
    "PUREHAND",
    "RUMALAYA FORTE TABLETS",
    "GASEX GINGER",
    "HIMCOCID",
    "HUDUCHI",
    "KOFLET-SF 100",
    "PAIN RELIEF",
    "GRAND",
)
for i, it in enumerate(r.get("line_items") or []):
    name = it.get("product_name") or ""
    if any(w in name.upper() for w in watch) or i < 5:
        print(
            "%02d|%r|pack=%r|op=%s/%s|rc=%s/%s|sl=%s/%s|cl=%s/%s"
            % (
                i,
                name,
                it.get("packing"),
                it.get("opening_qty"),
                it.get("opening_value"),
                it.get("receipts_qty"),
                it.get("receipts_value"),
                it.get("sales_qty"),
                it.get("sales_value"),
                it.get("closing_qty"),
                it.get("closing_value"),
            )
        )
Path("_stkcsum7_fix.json").write_text(
    json.dumps(r, indent=2, default=str), encoding="utf-8"
)
print("wrote _stkcsum7_fix.json")

"""Smoke sanitize + reconcile on StkCSum native output."""
from pathlib import Path
import json
import copy

from services.stock_native_resolver import parse_grouped_qty_value_pdf
from services.sales_statement_extractor import _sanitize_numeric_overrides
from services.stock_reconciliation import apply_stock_reconciliation, reconcile_row

pdf = Path(r"C:\Users\Prerana Bhalerao\Downloads\StkCSum-7.pdf")
r = parse_grouped_qty_value_pdf(pdf.read_bytes(), pdf.name)
assert r is not None
r = _sanitize_numeric_overrides(r, report_only=False, stage="lines")
r = apply_stock_reconciliation(r, request_id="smoke")

fails = []
for it in r.get("line_items") or []:
    extra = it.get("extra") or {}
    if extra.get("reconciliation_failed") or extra.get("stock_identity_ok") is False:
        fails.append(
            (
                it.get("product_name"),
                it.get("opening_qty"),
                it.get("receipts_qty"),
                it.get("sales_qty"),
                it.get("closing_qty"),
                it.get("closing_value"),
                (extra.get("reconciliation") or {}).get("actual_closing_qty"),
                extra.get("rejected_closing_value"),
            )
        )

print("fail_count", (r.get("totals") or {}).get("extra", {}).get("stock_identity_fail_count"))
print("fails", len(fails))
for f in fails:
    print(" ", f)

watch = (
    "COLD BALM 10GM",
    "HIMCOCID",
    "PAIN RELIEF",
    "STREESS",
    "TENTEX",
    "HUDUCHI",
    "ANTIHAIR",
    "OSTEGOSAGE",
    "KARELA",
)
for it in r.get("line_items") or []:
    n = it.get("product_name") or ""
    if any(w in n.upper() for w in watch):
        extra = it.get("extra") or {}
        print(
            "OK" if extra.get("stock_identity_ok") else "FAIL",
            n,
            "cl",
            it.get("closing_qty"),
            it.get("closing_value"),
            "rej",
            extra.get("rejected_closing_value"),
            "actual",
            (extra.get("reconciliation") or {}).get("actual_closing_qty"),
        )

Path("_stkcsum7_recon.json").write_text(
    json.dumps(r, indent=2, default=str), encoding="utf-8"
)
print("wrote _stkcsum7_recon.json")

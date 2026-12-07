import json
from pathlib import Path

r = json.loads(Path("_stkcsum7_out.json").read_text(encoding="utf-8"))
print("method", (r.get("totals") or {}).get("extra", {}).get("extraction_method"))
print("items", len(r.get("line_items") or []))
print(
    "meta",
    r.get("stockist_name"),
    r.get("stockist_address"),
    r.get("company_name"),
    r.get("period_from"),
    r.get("period_to"),
    r.get("report_title"),
)
for i, it in enumerate(r.get("line_items") or []):
    print(
        "%02d|%r|pack=%r|op=%s/%s|rc=%s/%s|sl=%s/%s|cl=%s/%s"
        % (
            i,
            it.get("product_name"),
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

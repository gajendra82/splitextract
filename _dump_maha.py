import json
from pathlib import Path

r = json.loads(Path("_mahalaxmi_out.json").read_text(encoding="utf-8"))
items = r.get("line_items") or []
for it in items:
    print(
        f"{str(it.get('product_name')):40} pack={str(it.get('packing')):10} "
        f"o={it.get('opening_qty')} r={it.get('receipts_qty')} "
        f"s={it.get('sales_qty')} c={it.get('closing_qty')} "
        f"ov={it.get('opening_value')} rv={it.get('receipts_value')} "
        f"sv={it.get('sales_value')} cv={it.get('closing_value')}"
    )
print("company", r.get("company_name"))
print("source", r.get("source_format"), r.get("parser"))
t = r.get("totals") or {}
print(
    "totals",
    {
        k: t.get(k)
        for k in (
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
            "opening_qty",
            "receipts_qty",
        )
    },
)
ex = t.get("extra") or {}
print("stock_validation", ex.get("stock_validation") or t.get("stock_validation"))
print("n", len(items), "fail", ex.get("stock_identity_fail_count"))

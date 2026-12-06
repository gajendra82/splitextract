import json
import os

os.environ["ENABLE_EXTRACTION_CACHE"] = "false"

from services.sales_statement_extractor import extract_sales_statement

path = r"C:\Users\Prerana Bhalerao\Downloads\Sango oct statement.PDF"
res = extract_sales_statement(open(path, "rb").read(), "Sango oct statement.PDF")
extra = (res.get("totals") or {}).get("extra") or {}
items = res.get("line_items") or []

print("stockist", res.get("stockist_name"))
print("company", res.get("company_name"))
print("title", res.get("report_title"))
print("method", extra.get("extraction_method"))
print(
    "totals",
    {
        k: res.get("totals", {}).get(k)
        for k in ["sales_value", "closing_value", "receipts_value"]
    },
)
print(
    "line_sales_sum",
    extra.get("product_line_sales_value_sum") or extra.get("line_sales_value_sum"),
)
print(
    "line_closing_sum",
    extra.get("product_line_closing_value_sum")
    or extra.get("line_closing_value_sum"),
)
print("total_mismatch", extra.get("TOTAL_MISMATCH") or extra.get("total_mismatch"))
print("stock_validation", extra.get("stock_validation") or res.get("stock_validation"))
print("identity_fail", extra.get("stock_identity_fail_count"))

focus = (
    "SHADTA",
    "SHATAVARI",
    "GERIFORTE SYP",
    "GERIFORTE TAB",
    "EVECARE FORTE",
    "HIORA D",
    "HIORA K TOOTH",
    "LIV 52 DS SYP",
    "SUDDHA",
    "BONNISPAZ",
    "Document",
    "Footer",
)
for it in items:
    nu = str(it.get("product_name") or "").upper()
    if any(x in nu for x in focus):
        print(
            {
                k: it.get(k)
                for k in [
                    "product_name",
                    "packing",
                    "opening_qty",
                    "receipts_qty",
                    "sales_qty",
                    "closing_qty",
                    "sales_value",
                    "closing_value",
                ]
            },
            "order",
            (it.get("extra") or {}).get("order_qty"),
            "status",
            (it.get("extra") or {}).get("row_status"),
        )

bt = [
    (it.get("product_name"), it.get("packing"))
    for it in items
    if "`" in str(it.get("packing") or "")
]
np = [
    it.get("product_name")
    for it in items
    if it.get("packing") in (None, "")
    and any(
        float(it.get(k) or 0)
        for k in ["opening_qty", "receipts_qty", "sales_qty", "closing_qty"]
    )
]
nc = [
    (it.get("product_name"), it.get("closing_qty"), (it.get("extra") or {}).get("row_status"))
    for it in items
    if it.get("closing_qty") is None
]
print("backtick packs", bt)
print("null pack active", np)
print("null closing", nc)

# sales value anomalies: sales_qty==0 but sales_value>0, or order money
for it in items:
    sq = float(it.get("sales_qty") or 0)
    sv = it.get("sales_value")
    oq = (it.get("extra") or {}).get("order_qty")
    if (sq == 0 and sv not in (None, "", 0, 0.0) and float(sv or 0) > 0) or (
        oq not in (None, "", 0, 0.0) and abs(float(oq)) >= 1 and ("." in str(oq))
    ):
        print(
            "anomaly",
            it.get("product_name"),
            "sales_qty",
            sq,
            "sales_value",
            sv,
            "order",
            oq,
            "closing_value",
            it.get("closing_value"),
        )

open("_sango_followup.json", "w", encoding="utf-8").write(
    json.dumps(res, indent=2, default=str)[:500000]
)
print("n=", len(items))

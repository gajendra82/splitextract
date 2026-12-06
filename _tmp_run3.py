from services.stock_row_classifier import expected_closing, read_row_fields, classify_result
from services.sales_statement_extractor import extract_sales_statement
path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
with open(path,"rb") as f:
    result = extract_sales_statement(f.read(), "NHMAZ.pdf")
tot = result["totals"]; ex = tot.get("extra") or {}
print("method", ex.get("extraction_method"), "schema", ex.get("swilerp_retrn_schema"))
print("sales_qty", tot.get("sales_qty"), "sales_value", tot.get("sales_value"))
print("closing_qty", tot.get("closing_qty"), "closing_value", tot.get("closing_value"))
print("surplus", tot.get("surplus_qty") or ex.get("surplus_qty"), "shortage", tot.get("shortage_qty") or ex.get("shortage_qty"))
print("mismatch", ex.get("total_mismatch"), "recovery", ex.get("sales_total_value_recovery"))
print("n", len(result["line_items"]))
for it in result["line_items"]:
    fields = read_row_fields(it)
    exp = expected_closing(fields)
    print(repr(it["product_name"]), "|", repr(it.get("packing")),
          "sale", it.get("sales_qty"), "cl", it.get("closing_qty"),
          "exp_cl", exp, "ok", abs((exp or 0)-float(it.get("closing_qty") or 0))<=1.0,
          "pret", it.get("purchase_return_qty"), "sur", (it.get("extra") or {}).get("surplus_qty"),
          "sh", (it.get("extra") or {}).get("shortage_qty"), "ed", it.get("expiry_damage_qty"))
summary = classify_result(result)
print("valid_ratio", summary.get("valid_ratio"), summary.get("row_status_counts"))

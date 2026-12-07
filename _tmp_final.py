from services.sales_statement_extractor import extract_sales_statement
from services.stock_row_classifier import classify_result, expected_closing, read_row_fields
path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
with open(path,"rb") as f:
    result = extract_sales_statement(f.read(), "NHMAZ.pdf")
tot = result["totals"]; ex = tot.get("extra") or {}
print("method", ex.get("extraction_method"))
print("sales_qty", tot.get("sales_qty"), "sales_value", tot.get("sales_value"))
print("closing_qty", tot.get("closing_qty"), "closing_value", tot.get("closing_value"))
print("surplus", tot.get("surplus_qty") or ex.get("surplus_qty"), "shortage", tot.get("shortage_qty") or ex.get("shortage_qty"))
print("recovery", ex.get("sales_total_value_recovery"))
print("mismatch", ex.get("total_mismatch"), ex.get("total_row_format"))
print("n", len(result["line_items"]))
for it in result["line_items"]:
    print(repr(it["product_name"]), "|", repr(it.get("packing")),
          "op", it.get("opening_qty"), "sale", it.get("sales_qty"), "cl", it.get("closing_qty"),
          "tot", (it.get("extra") or {}).get("total_stock_qty"),
          "pret", it.get("purchase_return_qty"), "exp_cl", expected_closing(read_row_fields(it)))
print("classify", classify_result(result).get("valid_ratio"), classify_result(result).get("row_status_counts"))

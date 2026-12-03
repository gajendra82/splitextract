from services.sales_statement_extractor import extract_sales_statement
from services.stock_row_classifier import classify_result
path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
with open(path,"rb") as f:
    result = extract_sales_statement(f.read(), "NHMAZ.pdf")
tot = result["totals"]; ex = tot.get("extra") or {}
print("OK" if (
  len(result["line_items"])==12
  and tot.get("sales_qty")==528322.0
  and tot.get("sales_value")==528322.0
  and tot.get("closing_qty")==51166.0
  and tot.get("closing_value") in (None,)
  and any(i["product_name"]=="LIV 52 TAB" for i in result["line_items"])
  and any(i["product_name"]=="CLARINA ANTI ACNE C" and i.get("packing") in ("30GM","30 GM") for i in result["line_items"])
) else "FAIL")
print("sales_qty", tot.get("sales_qty"), "sv", tot.get("sales_value"), "cq", tot.get("closing_qty"), "cv", tot.get("closing_value"))
print("n", len(result["line_items"]), "classify", classify_result(result).get("valid_ratio"), classify_result(result).get("row_status_counts"))
liv=next(i for i in result["line_items"] if i["product_name"]=="LIV 52 TAB")
print("LIV52", liv.get("packing"), liv.get("opening_qty"), liv.get("sales_qty"), liv.get("closing_qty"))

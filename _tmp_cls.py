from services.sales_statement_extractor import extract_sales_statement
from services.stock_row_classifier import classify_result, classify_row, read_row_fields, expected_closing
path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
with open(path,"rb") as f:
    result = extract_sales_statement(f.read(), "NHMAZ.pdf")
s = classify_result(result)
for row in s.get("rows") or []:
    if row.get("status") not in ("VALID",):
        print(row)
for it in result["line_items"]:
    fields = read_row_fields(it)
    status, info = classify_row(fields)
    if status.value != "VALID":
        print(it["product_name"], status, info, "fields", fields, "exp", expected_closing(fields))

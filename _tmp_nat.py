import fitz
from services.sales_statement_extractor import _parse_swilerp_retrn_sales_stock_pdf, _pdf_maybe_native_resolver
path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
doc = fitz.open(path)
raw = _parse_swilerp_retrn_sales_stock_pdf(doc, "NHMAZ.pdf")
with open(path,"rb") as f: data=f.read()
out = _pdf_maybe_native_resolver(raw, data, "NHMAZ.pdf")
t=out["totals"]; e=t.get("extra") or {}
print("method", e.get("extraction_method"), "native?", e.get("native_resolver"))
print("sq", t.get("sales_qty"), "sv", t.get("sales_value"), "cq", t.get("closing_qty"), "cv", t.get("closing_value"))
print("n", len(out.get("line_items") or []))
print("keys", sorted(e.keys())[:40])

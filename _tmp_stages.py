import copy, fitz
from services.sales_statement_extractor import _parse_swilerp_retrn_sales_stock_pdf, _sanitize_statement_financials, _apply_stock_identity_validation, _ensure_stock_qty_value_fields
from services.stock_native_resolver import (
 repair_opbal_qty_only_fields, apply_universal_sales_qty_value_guard,
 apply_sales_total_value_recovery_fallback, apply_universal_sales_qty_value_fallback,
 apply_universal_stock_footer_financials, force_total_value_into_line_sales_sum,
)
from services.stock_reconciliation import apply_stock_reconciliation

path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
doc=fitz.open(path)
raw=_parse_swilerp_retrn_sales_stock_pdf(doc,"NHMAZ.pdf")
with open(path,"rb") as f: data=f.read()

def show(l,r):
 t=r["totals"]; print(l, t.get("sales_qty"), t.get("sales_value"), t.get("closing_qty"), t.get("closing_value"))

r=copy.deepcopy(raw)
for name, fn in [
 ("sanitize", lambda x: _sanitize_statement_financials(x)),
 ("repair", repair_opbal_qty_only_fields),
 ("guard", apply_universal_sales_qty_value_guard),
 ("ident", _apply_stock_identity_validation),
 ("recon", lambda x: apply_stock_reconciliation(x, request_id="t", page=1)),
 ("ensure", _ensure_stock_qty_value_fields),
 ("footer", lambda x: apply_universal_stock_footer_financials(x, file_bytes=data)),
 ("recover", lambda x: apply_sales_total_value_recovery_fallback(x, file_bytes=data)),
 ("uqfallback", lambda x: apply_universal_sales_qty_value_fallback(x, file_bytes=data)),
 ("force", force_total_value_into_line_sales_sum),
]:
 r=fn(r); show(name,r)

import fitz, copy
from services.sales_statement_extractor import _parse_swilerp_retrn_sales_stock_pdf, _sanitize_statement_financials, _apply_stock_identity_validation
from services.stock_native_resolver import repair_opbal_qty_only_fields, apply_universal_sales_qty_value_guard, apply_sales_total_value_recovery_fallback
from services.stock_reconciliation import apply_stock_reconciliation

path = r"C:\Users\Prerana Bhalerao\Downloads\NHMAZ_SalesAndStockStatement (1).pdf"
doc = fitz.open(path)
raw = _parse_swilerp_retrn_sales_stock_pdf(doc, "NHMAZ.pdf")
def show(label, r):
    t=r["totals"]; e=t.get("extra") or {}
    print(label, "sq", t.get("sales_qty"), "sv", t.get("sales_value"), "cq", t.get("closing_qty"), "cv", t.get("closing_value"), "rec", (e.get("sales_total_value_recovery") or {}).get("status"), "fmt", e.get("total_row_format"))

show("raw", raw)
r = _sanitize_statement_financials(copy.deepcopy(raw))
show("sanitize", r)
r = repair_opbal_qty_only_fields(r)
show("repair_opbal", r)
r = apply_universal_sales_qty_value_guard(r)
show("universal", r)
r = _apply_stock_identity_validation(r)
show("identity", r)
r = apply_stock_reconciliation(r, request_id="t", page=1)
show("recon", r)
with open(path,"rb") as f: data=f.read()
r = apply_sales_total_value_recovery_fallback(copy.deepcopy(raw), file_bytes=data)
show("recovery_on_raw", r)

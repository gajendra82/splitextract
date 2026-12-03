from tests.test_swil_stacked_opbal_rcpt_oth import *
import inspect
# find INLINE sample
import tests.test_swil_stacked_opbal_rcpt_oth as t
names=[n for n in dir(t) if "RETRN" in n.upper() or "INLINE" in n.upper()]
print(names)
for n in names:
    v=getattr(t,n)
    if isinstance(v,str) and len(v)>50:
        from services.sales_statement_extractor import _is_swilerp_retrn_sales_stock_text, _swil_retrn_qty_schema
        print(n, "retrn?", _is_swilerp_retrn_sales_stock_text(v), "schema", _swil_retrn_qty_schema(v))
        print(v[:500])
        print("---")

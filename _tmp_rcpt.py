from tests.test_swil_stacked_opbal_rcpt_oth import INLINE_11COL
from services.sales_statement_extractor import (
 _is_swil_stacked_opbal_rcpt_oth_format,
 _parse_swil_stacked_opbal_rcpt_oth_statement,
 _is_swilerp_retrn_sales_stock_text,
)
print("rcpt format", _is_swil_stacked_opbal_rcpt_oth_format(INLINE_11COL))
print("retrn?", _is_swilerp_retrn_sales_stock_text(INLINE_11COL))
r=_parse_swil_stacked_opbal_rcpt_oth_statement(INLINE_11COL, "medico.pdf", "pdf")
print("result", None if r is None else (r.get("totals",{}).get("extra",{}).get("extraction_method"), len(r.get("line_items") or [])))

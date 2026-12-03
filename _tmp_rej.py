from services.sales_statement_extractor import (
 _parse_statement_total_row, _footer_qty_totals_implausible, _line_item_qty_sums,
 _reject_implausible_footer_qty_totals_enabled, empty_result, empty_line_item,
)
import os
from unittest import mock
text = (
 "PRODUCT NAME PACKING Op.Bal Receipt Total Issue Closing Dump Near Expiry\n"
 "GRAND TOTAL, | | s7isel 276461 0! + sas32i 2604! oo! ol 613321 29187! ol\n"
)
parsed=_parse_statement_total_row(text)
result=empty_result("t.jpg","jpg")
for op,rec,sale,cl in ((20,0,0,20),(110,1,46,65),(50,0,34,16),(69,0,25,44)):
    it=empty_line_item(); it.update(opening_qty=op,receipts_qty=rec,sales_qty=sale,closing_qty=cl); result["line_items"].append(it)
sums=_line_item_qty_sums(result)
print("sums", sums)
with mock.patch.dict(os.environ, {"STOCK_REJECT_IMPLAUSIBLE_FOOTER_QTY_TOTALS": "true"}):
    print("enabled", _reject_implausible_footer_qty_totals_enabled())
    print("reject", _footer_qty_totals_implausible(parsed, sums))

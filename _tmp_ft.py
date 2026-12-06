from services.sales_statement_extractor import _parse_statement_total_row, _apply_total_row_to_result, empty_result, empty_line_item
import os, json
from unittest import mock
text = (
 "PRODUCT NAME PACKING Op.Bal Receipt Total Issue Closing Dump Near Expiry\n"
 "GRAND TOTAL, | | s7isel 276461 0! + sas32i 2604! oo! ol 613321 29187! ol\n"
)
print(json.dumps(_parse_statement_total_row(text), indent=2, default=str)[:1500])
result = empty_result("tulsiyan.jpg", "jpg")
result["totals"]["extra"]["extraction_method"] = "swilerp_page_split_vision"
for op, rec, sale, cl in ((20.0,0,0,20),(110,1,46,65),(50,0,34,16),(69,0,25,44)):
    item=empty_line_item(); item["product_name"]="X"; item.update(opening_qty=op,receipts_qty=rec,sales_qty=sale,closing_qty=cl); result["line_items"].append(item)
with mock.patch.dict(os.environ, {"STOCK_REJECT_IMPLAUSIBLE_FOOTER_QTY_TOTALS": "true"}):
    out=_apply_total_row_to_result(result, text)
print("opening", out["totals"].get("opening_qty"), "src", out["totals"]["extra"].get("total_row_source"), "fmt", out["totals"]["extra"].get("total_row_format"), "rej", out["totals"]["extra"].get("total_row_rejected"))

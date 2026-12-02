"""OpStk|Rcpt|Sales|Closing Stock|Stock Value — qty-only Sales + money footer.

Layout family (Stock And Sale Report(Month)): no per-row Sale Val; footer holds
Op/Purchase/Sales/Cl Stock Value. Sales qty stays on the Sales column; Stock
Value is closing_value only.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _finalize_op_stk_rcpts_stock_sale,
    _op_stk_null_unprinted_line_sales_value,
    _parse_labeled_stock_value_footer,
    empty_result,
)

_LIVE = os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
_FIXTURE_312 = Path(r"C:\Users\adity\Downloads\312.jpg")


def _row(
    name: str,
    *,
    packing: str,
    opening: float,
    receipts: float,
    sales: float,
    closing: float,
    stock_value: float,
) -> dict:
    return {
        "product_name": name,
        "packing": packing,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "purchase_qty": None,
        "sales_qty": sales,
        # Vision often emits 0 when Sale Val column is absent.
        "sales_value": 0.0,
        "closing_qty": closing,
        "closing_value": stock_value,
        "extra": {"field_source": {}},
    }


class OpStkRcptSalesClosingStockValueTests(unittest.TestCase):
    def test_footer_op_cl_stock_value_labels(self):
        found = _parse_labeled_stock_value_footer(
            "Op Stock Value 472114.42\n"
            "Purchase Value .00\n"
            "Sales Value 190986.65\n"
            "Cl Stock Value 266111.61\n"
        )
        self.assertEqual(found["opening_value"], 472114.42)
        self.assertEqual(found["purchase_value"], 0.0)
        self.assertEqual(found["sales_value"], 190986.65)
        self.assertEqual(found["closing_value"], 266111.61)

    def test_finalize_keeps_sales_qty_nulls_unprinted_sales_value(self):
        result = empty_result("312.jpg", "jpg")
        result["stockist_name"] = "SRI KUMARAN PHARMA"
        result["company_name"] = "HIMALAYA-OTX"
        result["report_title"] = "Stock And Sale Report(Month)"
        result["period_from"] = "2026-10-01"
        result["period_to"] = "2026-10-31"
        result["line_items"] = [
            _row(
                "GASEX--TAB 100'S",
                packing="100'S",
                opening=3000,
                receipts=0,
                sales=1311,
                closing=1689,
                stock_value=239362.55,
            ),
            _row(
                "RUMALAYA -- FORTE--TAB 30'S",
                packing="30'S",
                opening=100,
                receipts=0,
                sales=0,
                closing=100,
                stock_value=15430.38,
            ),
            _row(
                "RUMALAYA -- LINIMENT 60ML",
                packing="60 ML",
                opening=100,
                receipts=0,
                sales=0,
                closing=100,
                stock_value=11318.69,
            ),
            _row(
                "TENTEX -- ROYAL-- CAPS 10'S",
                packing="10'S",
                opening=100,
                receipts=0,
                sales=100,
                closing=0,
                stock_value=0.0,
            ),
        ]
        result["totals"] = {
            "sales_value": 190986.65,
            "closing_value": 266111.61,
            "extra": {
                "opening_value": 472114.42,
                "purchase_value": 0.0,
            },
        }
        out = _finalize_op_stk_rcpts_stock_sale(result, ocr_text="")
        items = out["line_items"]
        self.assertEqual(len(items), 4)
        gasex = items[0]
        self.assertEqual(gasex["sales_qty"], 1311)
        self.assertIsNone(gasex["sales_value"])
        self.assertEqual(gasex["closing_value"], 239362.55)
        self.assertEqual(gasex["purchase_qty"], 0)
        self.assertEqual(
            ((gasex.get("extra") or {}).get("field_source") or {}).get("sales_value"),
            "missing",
        )
        tentex = items[3]
        self.assertEqual(tentex["sales_qty"], 100)
        self.assertEqual(tentex["closing_qty"], 0)
        self.assertIsNone(tentex["sales_value"])
        tot = out["totals"]
        self.assertEqual(tot["sales_value"], 190986.65)
        self.assertEqual(tot["closing_value"], 266111.61)
        self.assertEqual(tot["extra"].get("opening_value"), 472114.42)
        self.assertEqual(tot["extra"].get("purchase_value"), 0.0)
        self.assertEqual(
            tot["extra"].get("extraction_method"), "op_stk_rcpts_stock_sale_vision"
        )
        self.assertEqual(tot["extra"].get("layout"), "op_stk_rcpts_sales_closing")
        self.assertTrue(tot["extra"].get("no_line_sales_value"))

    def test_null_helper_keeps_printed_line_sales_value(self):
        result = empty_result("with_sl_value.jpg", "jpg")
        result["line_items"] = [
            {
                "product_name": "SAMPLE",
                "opening_qty": 30,
                "receipts_qty": 0,
                "sales_qty": 15,
                "sales_value": 100.5,
                "closing_qty": 15,
                "closing_value": 200.0,
                "extra": {},
            }
        ]
        out = _op_stk_null_unprinted_line_sales_value(result)
        self.assertEqual(out["line_items"][0]["sales_value"], 100.5)

    @unittest.skipUnless(
        _LIVE and _FIXTURE_312.exists(),
        "needs STOCK_TEST_ALLOW_LIVE_GEMINI=1 and 312.jpg fixture",
    )
    def test_live_312_jpg_sales_qty_and_footer(self):
        from services.sales_statement_extractor import extract_sales_statement

        path = _FIXTURE_312
        result = extract_sales_statement(path.read_bytes(), path.name)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("layout"), "op_stk_rcpts_sales_closing")
        by_name = {
            str(i.get("product_name") or ""): i for i in (result.get("line_items") or [])
        }
        gasex = by_name.get("GASEX--TAB 100'S") or next(
            (i for n, i in by_name.items() if "GASEX" in n.upper()), None
        )
        self.assertIsNotNone(gasex)
        self.assertEqual(float(gasex["sales_qty"]), 1311.0)
        self.assertEqual(float(gasex["opening_qty"]), 3000.0)
        self.assertEqual(float(gasex["closing_qty"]), 1689.0)
        self.assertEqual(float(gasex["closing_value"]), 239362.55)
        # No Sale Val column — null (not invented 0 / Stock Value).
        self.assertTrue(
            gasex.get("sales_value") in (None, "")
            or abs(float(gasex.get("sales_value") or 0)) < 0.01
        )
        self.assertAlmostEqual(
            float(result["totals"]["sales_value"]), 190986.65, places=2
        )
        self.assertAlmostEqual(
            float(result["totals"]["closing_value"]), 266111.61, places=2
        )


if __name__ == "__main__":
    unittest.main()

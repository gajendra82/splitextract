"""Op_Stk Layout E: OPENING VALUE + ISSUE VALUE on STOCK & SALES STATEMENT."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _apply_parsed_sales_json,
    empty_result,
)


class TestOpStkOricQtyValueOpeningValue(unittest.TestCase):
    def test_parsed_opening_value_and_issue_value_kept(self):
        parsed = {
            "stockist_name": "SHRI NARENDRA MEDICAL & GENERAL STORES",
            "company_name": "HIMALAYA ZANDRA",
            "report_title": "STOCK & SALES STATEMENT",
            "period_from": "2026-10-01",
            "period_to": "2026-10-31",
            "totals": {
                "sales_value": 39389.44,
                "closing_value": 72494.25,
                "extra": {"opening_value": 109964.55},
            },
            "line_items": [
                {
                    "product_name": "BONNISAN DROP 30ML",
                    "opening_qty": 24,
                    "opening_value": 1791.84,
                    "receipts_qty": 0,
                    "purchase_value": 0,
                    "sales_qty": 7,
                    "sales_value": 544.04,
                    "closing_qty": 17,
                    "closing_value": 1269.22,
                },
                {
                    "product_name": "INTIMA 100ML",
                    "opening_qty": 24,
                    "opening_value": 2766.24,
                    "receipts_qty": 0,
                    "sales_qty": 24,
                    "sales_value": 3166.23,
                    "closing_qty": 0,
                    "closing_value": 0,
                },
            ],
        }
        result = _apply_parsed_sales_json(empty_result("n.jpg", "jpg"), parsed)
        by = {
            str(i.get("product_name") or "").upper(): i
            for i in result["line_items"]
        }
        bonni = by["BONNISAN DROP 30ML"]
        self.assertEqual(bonni["sales_qty"], 7.0)
        self.assertEqual(bonni["sales_value"], 544.04)
        self.assertEqual(bonni["closing_value"], 1269.22)
        self.assertEqual(bonni["opening_value"], 1791.84)
        self.assertEqual(bonni["extra"]["opening_value"], 1791.84)
        intima = by["INTIMA 100ML"]
        self.assertEqual(intima["sales_qty"], 24.0)
        self.assertEqual(intima["sales_value"], 3166.23)
        self.assertEqual(intima["opening_value"], 2766.24)
        self.assertEqual(result["totals"]["sales_value"], 39389.44)
        self.assertEqual(result["totals"]["extra"]["opening_value"], 109964.55)


if __name__ == "__main__":
    unittest.main()

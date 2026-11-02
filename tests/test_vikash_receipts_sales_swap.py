"""Vikash Stock Report: Sl.Qnt must not land in receipts_qty."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _fix_swapped_receipts_and_sales,
    _sanitize_statement_financials,
)


class VikashReceiptsSalesSwapTest(unittest.TestCase):
    def test_swaps_sl_qty_misplaced_in_receipts(self):
        result = {
            "stockist_name": "NEW VIKASH MEDICAL AGENCY",
            "line_items": [
                {
                    "product_name": "ACINIL-O LIQUID 200ML",
                    "opening_qty": 139.0,
                    "receipts_qty": 20.0,  # wrongly holds Sl.Qnt
                    "sales_qty": 0.0,
                    "sales_value": 2759.04,
                    "closing_qty": 119.0,
                    "closing_value": 12878.53,
                },
                {
                    "product_name": "AuroBl",
                    "opening_qty": 12.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 10.0,  # already correct
                    "sales_value": 3620.54,
                    "closing_qty": 2.0,
                    "closing_value": 565.72,
                },
                {
                    "product_name": "Aurogestrone SR 300",
                    "opening_qty": 65.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "sales_value": 0.0,
                    "closing_qty": 65.0,
                    "closing_value": 22340.0,
                },
            ],
            "totals": {"sales_value": 6380.0, "closing_value": 1.0, "extra": {}},
        }

        fixed = _sanitize_statement_financials(result)
        items = fixed["line_items"]

        self.assertEqual(items[0]["receipts_qty"], 0.0)
        self.assertEqual(items[0]["sales_qty"], 20.0)
        self.assertTrue(items[0]["extra"].get("receipts_sales_swapped"))

        self.assertEqual(items[1]["receipts_qty"], 0.0)
        self.assertEqual(items[1]["sales_qty"], 10.0)
        self.assertFalse(bool((items[1].get("extra") or {}).get("receipts_sales_swapped")))

        self.assertEqual(items[2]["sales_qty"], 0.0)
        self.assertEqual(fixed["totals"]["extra"].get("receipts_sales_swap_count"), 1)
        self.assertEqual(fixed["totals"]["extra"].get("sales_qty"), 30.0)

    def test_direct_fix_helper(self):
        result = {
            "line_items": [
                {
                    "product_name": "ENTORAFT SUS",
                    "opening_qty": 20.0,
                    "receipts_qty": 18.0,
                    "sales_qty": 0.0,
                    "sales_value": 3916.21,
                    "closing_qty": 2.0,
                }
            ],
            "totals": {"extra": {}},
        }
        fixed = _fix_swapped_receipts_and_sales(result)
        item = fixed["line_items"][0]
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["sales_qty"], 18.0)


if __name__ == "__main__":
    unittest.main()

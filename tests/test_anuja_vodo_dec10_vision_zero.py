"""Anuja Dec 10: re-read a vision sheet that zeroed sales and closing.

The re-read is another vision pass. It must not fill sales from
opening + receipts − closing, and it must not run after the Gemini
budget is already spent.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _item_movement_qty_write_enabled,
    _looks_like_vision_all_sales_closing_zero,
    _op_stk_identity_sales_write_enabled,
    _repair_vision_all_zero_sales_closing,
    _zl_secondary_write_derived_sales_enabled,
)
from services.stock_native_resolver import sahil_repairs_write_printed_qty
from services.stock_vision_table import _zl_opening_primary_closing_rate_value_enabled


def _zero_sheet(n=10, method="vision_table", sales=0.0, closing=0.0):
    return {
        "line_items": [
            {
                "product_name": f"ITEM {i}",
                "opening_qty": 10.0 + i,
                "sales_qty": sales,
                "closing_qty": closing,
            }
            for i in range(n)
        ],
        "totals": {"extra": {"extraction_method": method, "gemini_calls": 0}},
    }


class VisionAllZeroSalesClosingRepair(unittest.TestCase):
    def test_detector_requires_vision_method_and_mostly_zero_sq_cq(self):
        self.assertFalse(
            _looks_like_vision_all_sales_closing_zero(
                _zero_sheet(method="zl_secondary_xlsx")
            )
        )
        self.assertFalse(_looks_like_vision_all_sales_closing_zero(_zero_sheet(n=7)))
        self.assertFalse(
            _looks_like_vision_all_sales_closing_zero(_zero_sheet(sales=4.0, closing=6.0))
        )
        sheet = _zero_sheet()
        for item in sheet["line_items"][:2]:
            item["sales_qty"] = 3.0
            item["closing_qty"] = 7.0
        self.assertFalse(_looks_like_vision_all_sales_closing_zero(sheet))
        self.assertTrue(_looks_like_vision_all_sales_closing_zero(_zero_sheet()))

    def test_reread_adopts_code_item_sales_without_identity_math(self):
        original = _zero_sheet()
        replacement = {
            "line_items": [
                {
                    "product_name": f"ITEM {i}",
                    "opening_qty": 10.0 + i,
                    "sales_qty": 4.0,
                    "closing_qty": 6.0 + i,
                }
                for i in range(10)
            ],
            "totals": {"extra": {"extraction_method": "code_item_stock_statement_photo"}},
        }
        with patch(
            "services.sales_statement_extractor._extract_code_item_stock_statement_vision",
            return_value=replacement,
        ) as vision:
            out = _repair_vision_all_zero_sales_closing(original, b"img", "frontier.jpg", ".jpg")
        vision.assert_called_once()
        self.assertTrue(out["totals"]["extra"]["vision_zero_sq_cq_repair"])
        self.assertEqual(out["totals"]["extra"]["vision_zero_sq_cq_original_method"], "vision_table")
        self.assertEqual(out["line_items"][0]["sales_qty"], 4.0)
        self.assertEqual(out["line_items"][0]["closing_qty"], 6.0)
        self.assertEqual(original["line_items"][0]["sales_qty"], 0.0)

    def test_weak_reread_keeps_the_original_zeros(self):
        original = _zero_sheet()
        weak = {
            "line_items": [
                {"product_name": "ITEM 0", "opening_qty": 10.0, "sales_qty": 1.0, "closing_qty": 9.0},
                {"product_name": "ITEM 1", "opening_qty": 8.0, "sales_qty": 0.0, "closing_qty": 8.0},
            ],
            "totals": {"extra": {}},
        }
        with patch(
            "services.sales_statement_extractor._extract_code_item_stock_statement_vision",
            return_value=weak,
        ):
            out = _repair_vision_all_zero_sales_closing(original, b"img", "frontier.jpg", ".jpg")
        self.assertIs(out, original)
        self.assertEqual(out["line_items"][0]["sales_qty"], 0.0)
        self.assertNotIn("vision_zero_sq_cq_repair", out["totals"]["extra"])

    def test_spent_gemini_budget_does_not_reread(self):
        original = _zero_sheet()
        original["totals"]["extra"]["gemini_calls"] = 2
        with patch(
            "services.sales_statement_extractor._extract_code_item_stock_statement_vision",
        ) as vision:
            out = _repair_vision_all_zero_sales_closing(original, b"img", "frontier.jpg", ".jpg")
        vision.assert_not_called()
        self.assertIs(out, original)
        self.assertEqual(out["line_items"][0]["sales_qty"], 0.0)

    def test_approval_switches_stay_off(self):
        self.assertFalse(sahil_repairs_write_printed_qty())
        self.assertFalse(_op_stk_identity_sales_write_enabled())
        self.assertFalse(_item_movement_qty_write_enabled())
        self.assertFalse(_zl_opening_primary_closing_rate_value_enabled())
        self.assertFalse(_zl_secondary_write_derived_sales_enabled())
        from app import statement_url_login_credentials

        self.assertIsNone(statement_url_login_credentials("http://example.test/statement"))


if __name__ == "__main__":
    unittest.main()

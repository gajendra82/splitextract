"""Universal sales_qty ↔ sales_value guard (all stockist layout families).

PDF/Excel extracts sometimes park Sale Qty under sales_value or money under
sales_qty when Free/Ret blanks shift columns. This guard re-slots printed
numbers only — never invents sales_value from rate × qty.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.stock_native_resolver import (
    apply_universal_sales_qty_value_guard,
    _repair_sales_qty_value_pair,
)


class UniversalSalesQtyValueGuardTests(unittest.TestCase):
    def test_unswap_money_in_qty_and_qty_in_value(self):
        item = {
            "product_name": "ABANA TAB",
            "sales_qty": 1931.45,
            "sales_value": 12.0,
            "extra": {"field_source": {}},
        }
        self.assertTrue(_repair_sales_qty_value_pair(item))
        self.assertEqual(item["sales_qty"], 12.0)
        self.assertEqual(item["sales_value"], 1931.45)
        self.assertIn(
            "UNIVERSAL_SALES_QTY_VALUE_GUARD",
            item["extra"]["flags"],
        )

    def test_clear_qty_copied_into_sales_value(self):
        item = {
            "product_name": "BONNISAN",
            "sales_qty": 18.0,
            "sales_value": 18.0,
            "extra": {"field_source": {}},
        }
        self.assertTrue(_repair_sales_qty_value_pair(item))
        self.assertEqual(item["sales_qty"], 18.0)
        self.assertIsNone(item["sales_value"])
        self.assertEqual(item["extra"]["field_source"]["sales_value"], "missing")

    def test_move_money_from_qty_when_value_blank(self):
        item = {
            "product_name": "CYSTONE",
            "sales_qty": 2450.75,
            "sales_value": None,
            "extra": {"field_source": {}},
        }
        self.assertTrue(_repair_sales_qty_value_pair(item))
        self.assertIsNone(item["sales_qty"])
        self.assertEqual(item["sales_value"], 2450.75)
        self.assertEqual(item["extra"]["field_source"]["sales_qty"], "missing")

    def test_zero_sales_value_is_blank_not_qty_for_unswap(self):
        """Coerced 0 must not become sales_qty when money was parked in qty."""
        item = {
            "product_name": "OPTHACARE EYE DROP",
            "sales_qty": 30.26,
            "sales_value": 0.0,
            "extra": {"field_source": {}},
        }
        self.assertTrue(_repair_sales_qty_value_pair(item))
        self.assertIsNone(item["sales_qty"])
        self.assertEqual(item["sales_value"], 30.26)

    def test_large_whole_sales_qty_not_treated_as_money(self):
        """530 sold units must stay sales_qty (not unswapped into value)."""
        item = {
            "product_name": "LIV 52 DS TAB",
            "sales_qty": 530.0,
            "sales_value": 12.0,
            "extra": {"field_source": {}},
        }
        self.assertFalse(_repair_sales_qty_value_pair(item))
        self.assertEqual(item["sales_qty"], 530.0)
        self.assertEqual(item["sales_value"], 12.0)

    def test_leave_real_money_pair_alone(self):
        item = {
            "product_name": "LIV 52",
            "sales_qty": 24.0,
            "sales_value": 3891.20,
            "extra": {"field_source": {}},
        }
        self.assertFalse(_repair_sales_qty_value_pair(item))
        self.assertEqual(item["sales_qty"], 24.0)
        self.assertEqual(item["sales_value"], 3891.20)

    def test_totals_qty_sum_replaced_by_line_money_sum(self):
        result = {
            "line_items": [
                {"product_name": "A", "sales_qty": 10.0, "sales_value": 1500.50},
                {"product_name": "B", "sales_qty": 5.0, "sales_value": 800.25},
            ],
            "totals": {
                "sales_value": 15.0,  # collapsed to qty sum
                "extra": {},
            },
        }
        out = apply_universal_sales_qty_value_guard(result)
        self.assertAlmostEqual(out["totals"]["sales_value"], 2300.75, places=2)
        self.assertEqual(
            out["totals"]["extra"]["sales_value_source"],
            "universal_sales_qty_value_guard",
        )

    def test_qty_only_only_clears_copies(self):
        result = {
            "line_items": [
                {
                    "product_name": "A",
                    "sales_qty": 13.0,
                    "sales_value": 13.0,
                    "extra": {"field_source": {}},
                },
                {
                    "product_name": "B",
                    "sales_qty": 2450.75,
                    "sales_value": None,
                    "extra": {"field_source": {}},
                },
            ],
            "totals": {
                "sales_value": 250325.29,
                "extra": {"qty_only": True, "no_sales_value": True},
            },
        }
        out = apply_universal_sales_qty_value_guard(result)
        self.assertIsNone(out["line_items"][0]["sales_value"])
        # Must not promote money into sales_value on qty-only grids.
        self.assertEqual(out["line_items"][1]["sales_qty"], 2450.75)
        self.assertIsNone(out["line_items"][1]["sales_value"])
        self.assertAlmostEqual(out["totals"]["sales_value"], 250325.29, places=2)

    def test_kill_switch_off(self):
        item = {
            "product_name": "X",
            "sales_qty": 18.0,
            "sales_value": 18.0,
            "extra": {"field_source": {}},
        }
        result = {
            "line_items": [item],
            "totals": {"sales_value": None, "extra": {}},
        }
        with patch.dict(
            os.environ,
            {"STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD": "false"},
            clear=False,
        ):
            out = apply_universal_sales_qty_value_guard(result)
        self.assertEqual(out["line_items"][0]["sales_value"], 18.0)


if __name__ == "__main__":
    unittest.main()

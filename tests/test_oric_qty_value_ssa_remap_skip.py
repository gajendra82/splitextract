"""OPENING|VALUE|RECEIVE|ISSUE|CLOSING VALUE must not run SSA_PHYSICAL_REMAP.

Vision already maps ISSUE qty/value correctly. Treating money cells as the
TOTAL STOCK qty body parks ISSUE VALUE into sales_qty and EXPIRY day into
closing_qty.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _headers_look_like_oric_qty_value_pairs,
    _repair_ssa_analysis_item_from_physical_cells,
    _repair_ssa_analysis_result_from_physical_cells,
    _result_looks_like_ssa_analysis,
)
from services.stock_native_resolver import force_total_value_into_line_sales_sum
from services.stock_vision_table import _peel_vision_total_named_items


ORIC_HEADERS = [
    "PRODUCT DESCRIPTION",
    "OPENING",
    "OPENING",
    "RECEIVE",
    "RECEIVE",
    "ISSUE",
    "ISSUE",
    "CLOSING",
    "CLOSING",
    "EXPIRY STOCK",
]

ORIC_HEADERS_FULL = [
    "PRODUCT DESCRIPTION",
    "OPENING STOCK",
    "OPENING VALUE",
    "RECEIVE QUANTITY",
    "RECEIVE VALUE",
    "ISSUE QUANTITY",
    "ISSUE VALUE",
    "CLOSING STOCK",
    "CLOSING VALUE",
    "EXPIRY STOCK",
]

SSA_PURCHASE_HEADERS = [
    "ITEM DESCRIPTION",
    "OPENING STOCK",
    "PURCHASES",
    "SALE RETURN",
    "REPL./ OTHERS",
    "TOTAL STOCK",
    "SALES",
    "PURCHASE RETURN",
    "REPL./ OTHERS",
    "CLOSING STOCK",
    "RATE",
]


def _arjuna_item(*, headers=None):
    return {
        "product_name": "ARJUNA CAP",
        "packing": "60'S",
        "opening_qty": 30.0,
        "receipts_qty": 0.0,
        "sales_qty": 21.0,
        "closing_qty": 9.0,
        "sales_value": 4795.17,
        "closing_value": 1846.67,
        "extra": {
            "vision_column_headers": list(headers or ORIC_HEADERS),
            "physical_cells": {
                "0": "ARJUNA CAP 60'S",
                "1": "30",
                "2": "6155.57",
                "3": "0",
                "4": "0",
                "5": "21",
                "6": "4795.17",
                "7": "9",
                "8": "1846.67",
                "9": "01-Feb-28",
            },
            "field_source": {
                "opening_qty": "printed",
                "receipts_qty": "printed",
                "sales_qty": "printed",
                "closing_qty": "printed",
                "sales_value": "printed",
                "closing_value": "printed",
            },
        },
    }


class TestOricQtyValueSsaRemapSkip(unittest.TestCase):
    def test_headers_detect_truncated_and_full_oric(self):
        self.assertTrue(_headers_look_like_oric_qty_value_pairs(ORIC_HEADERS))
        self.assertTrue(_headers_look_like_oric_qty_value_pairs(ORIC_HEADERS_FULL))
        self.assertFalse(_headers_look_like_oric_qty_value_pairs(SSA_PURCHASE_HEADERS))

    def test_result_not_ssa_analysis_when_oric_headers(self):
        result = {
            "report_title": "HIMALAYA ZANDRA STOCK & SALES STATEMENT",
            "line_items": [_arjuna_item()],
        }
        self.assertFalse(_result_looks_like_ssa_analysis(result))

    def test_item_remap_skips_and_keeps_issue_qty(self):
        item = _arjuna_item()
        self.assertFalse(_repair_ssa_analysis_item_from_physical_cells(item))
        self.assertEqual(item["sales_qty"], 21.0)
        self.assertEqual(item["sales_value"], 4795.17)
        self.assertEqual(item["closing_qty"], 9.0)
        self.assertEqual(item["receipts_qty"], 0.0)

    def test_result_remap_skips_oric_even_with_analysis_title(self):
        item = _arjuna_item(headers=ORIC_HEADERS_FULL)
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [item],
            "totals": {"extra": {}},
        }
        _repair_ssa_analysis_result_from_physical_cells(result)
        self.assertEqual(item["sales_qty"], 21.0)
        self.assertEqual(item["sales_value"], 4795.17)
        self.assertEqual(item["closing_qty"], 9.0)
        self.assertNotIn("ssa_physical_remap_rows", result["totals"]["extra"])

    def test_high_value_last_sku_not_peeled_as_pack_rate_total(self):
        """Large ISSUE VALUE on last SKU must stay on the product, not become TOTAL.

        Pack|Rate peel used to treat raw money cells (52784.8) as footer-scale
        qty and synthesize --Total-->> , wiping LIV-52 and parking mid-list
        money as statement sales_value.
        """
        items = []
        for i in range(10):
            items.append(
                {
                    "product_name": f"SKU{i}",
                    "opening_qty": float(i + 1),
                    "receipts_qty": 0.0,
                    "sales_qty": float(i),
                    "closing_qty": 1.0,
                    "sales_value": float(100 + i),
                    "closing_value": 50.0,
                    "extra": {
                        "vision_column_headers": list(ORIC_HEADERS),
                    },
                }
            )
        items.append(
            {
                "product_name": "LIV-52 DS TAB 60S",
                "opening_qty": 311.0,
                "opening_value": 59027.8,
                "receipts_qty": 100.0,
                "purchase_value": 18980.0,
                "sales_qty": 263.0,
                "sales_value": 52784.8,
                "closing_qty": 148.0,
                "closing_value": 28090.4,
                "extra": {
                    "vision_column_headers": list(ORIC_HEADERS),
                    "vision_raw_cells": [
                        "LIV-52 DS TAB 60S",
                        "311",
                        "59027.8",
                        "100",
                        "18980",
                        "263",
                        "52784.8",
                        "148",
                        "28090.4",
                        "01-Jun-29",
                    ],
                    "physical_cells": {
                        "0": "LIV-52 DS TAB 60S",
                        "1": "311",
                        "2": "59027.8",
                        "3": "100",
                        "4": "18980",
                        "5": "263",
                        "6": "52784.8",
                        "7": "148",
                        "8": "28090.4",
                        "9": "01-Jun-29",
                    },
                },
            }
        )
        products, totals = _peel_vision_total_named_items(items)
        self.assertEqual(len(totals), 0)
        last = products[-1]
        self.assertEqual(last.get("product_name"), "LIV-52 DS TAB 60S")
        self.assertEqual(last.get("sales_qty"), 263.0)
        self.assertEqual(last.get("sales_value"), 52784.8)
        self.assertEqual(last.get("closing_value"), 28090.4)
        flags = (last.get("extra") or {}).get("flags") or []
        self.assertNotIn("PACK_RATE_TOTAL_ABSORBED_PEEL", flags)

    def test_force_total_rejects_mid_footer_smaller_than_line_sum(self):
        items = [
            {"product_name": f"S{i}", "sales_qty": 10.0, "sales_value": 5000.0 + i}
            for i in range(10)
        ]
        result = {
            "line_items": items,
            "totals": {
                "sales_qty": 100.0,
                "sales_value": 12000.0,
                "extra": {
                    "has_printed_sales_value": True,
                    "sales_value_source": "total_value_footer",
                },
            },
        }
        out = force_total_value_into_line_sales_sum(result)
        self.assertAlmostEqual(out["totals"]["sales_value"], 50045.0, places=2)
        self.assertEqual(
            out["totals"]["extra"].get("sales_value_source"),
            "line_sales_value_sum",
        )


if __name__ == "__main__":
    unittest.main()

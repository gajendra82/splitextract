"""Receipt/Pur + Issue/Sales + Shortage/Expiry must not run SSA purchase remap.

Vision already maps Op / Receipt / Issue / Closing. The purchase-grid remap
was reading 1X packing digits as opening and receipt qty.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _headers_look_like_swil_receipt_issue_value,
    _repair_ssa_analysis_result_from_physical_cells,
    _result_looks_like_ssa_analysis,
)
from services.stock_vision_table import (
    _adopt_longer_printed_value_total,
    dedupe_crop_overlap_rows,
)


SWIL_HEADERS = [
    "Code",
    "PRODUCT NAME",
    "PACKING",
    "Op.",
    "Opening Bal",
    "Receipt",
    "Receipt/Pur",
    "Total",
    "Issue",
    "Issue/Sales",
    "Shortage",
    "Shortage",
    "Expiry",
    "Expiry",
    "Closing",
    "Closi",
]


def _row(name, pack, cells, opening, receipt, sales, closing):
    return {
        "product_name": name,
        "packing": pack,
        "opening_qty": opening,
        "receipts_qty": receipt,
        "sales_qty": sales,
        "closing_qty": closing,
        "extra": {
            "vision_column_headers": list(SWIL_HEADERS),
            "physical_cells": cells,
        },
    }


class TestSwilReceiptIssueValueRemapSkip(unittest.TestCase):
    def test_headers_are_not_ssa_purchase_grid(self):
        self.assertTrue(_headers_look_like_swil_receipt_issue_value(SWIL_HEADERS))
        self.assertFalse(
            _headers_look_like_swil_receipt_issue_value(
                ["ITEM DESCRIPTION", "OPENING STOCK", "PURCHASES", "TOTAL STOCK"]
            )
        )

    def test_keeps_printed_qty_when_pack_is_1x(self):
        items = [
            _row(
                "KOFLET SF LINCTUS",
                "1X100",
                {
                    "0": "ZT014",
                    "1": "KOFLET SF LINCTUS",
                    "2": "1X100",
                    "3": "11",
                    "4": "411.76",
                    "5": "0",
                    "6": "0.00",
                    "7": "11",
                    "8": "0",
                    "9": "0.00",
                    "10": "0",
                    "11": "0",
                    "12": "0",
                    "13": "0.00",
                    "14": "11",
                },
                11.0,
                0.0,
                0.0,
                11.0,
            ),
            _row(
                "QUISTA DN 400G (VANI",
                "1 X400GM",
                {
                    "0": "ZT541",
                    "1": "QUISTA DN 400G (VANI",
                    "2": "1 X400GM",
                    "3": "0",
                    "4": "0.00",
                    "5": "0",
                    "6": "0.00",
                    "7": "0",
                    "8": "0",
                    "9": "0.00",
                    "10": "0",
                    "11": "0",
                    "12": "0",
                    "13": "0.00",
                    "14": "0",
                },
                0.0,
                0.0,
                0.0,
                0.0,
            ),
            _row(
                "FLORASANTE CAPSUL",
                "1X10",
                {
                    "0": "ZT541",
                    "1": "FLORASANTE CAPSUL",
                    "2": "1X10",
                    "3": "13",
                    "4": "2452.36",
                    "5": "0",
                    "6": "0.00",
                    "7": "13",
                    "8": "0",
                    "9": "0.00",
                    "10": "0",
                    "11": "0",
                    "12": "0",
                    "13": "0.00",
                    "14": "13",
                },
                13.0,
                0.0,
                0.0,
                13.0,
            ),
        ]
        result = {"report_title": "Sales & Stock Statement", "line_items": items}
        self.assertFalse(_result_looks_like_ssa_analysis(result))
        _repair_ssa_analysis_result_from_physical_cells(result)
        self.assertEqual(items[0]["opening_qty"], 11.0)
        self.assertEqual(items[0]["receipts_qty"], 0.0)
        self.assertEqual(items[0]["closing_qty"], 11.0)
        self.assertEqual(items[1]["opening_qty"], 0.0)
        self.assertEqual(items[1]["receipts_qty"], 0.0)
        self.assertEqual(items[2]["opening_qty"], 13.0)
        self.assertEqual(items[2]["closing_qty"], 13.0)
        self.assertNotIn(
            "ssa_physical_remap_rows",
            (result.get("totals") or {}).get("extra") or {},
        )


class TestSwilCropTwinDrop(unittest.TestCase):
    def test_drops_pack_digit_glued_into_the_name(self):
        headers = {"vision_column_headers": list(SWIL_HEADERS)}
        items = [
            {
                "product_name": "QUISTA KIDZ 200GM (C",
                "opening_qty": 10.0,
                "sales_qty": 3.0,
                "closing_qty": 7.0,
                "extra": dict(headers),
            },
            {
                "product_name": "QUISTA KIDZ 200GM (C1",
                "opening_qty": 10.0,
                "sales_qty": 3.0,
                "closing_qty": None,
                "extra": {},
            },
            {
                "product_name": "QUISTA DN 400G(MILK",
                "opening_qty": 3.0,
                "sales_qty": 2.0,
                "closing_qty": 1.0,
                "extra": dict(headers),
            },
        ]
        kept, _errs = dedupe_crop_overlap_rows(items)
        names = [it["product_name"] for it in kept]
        self.assertEqual(
            names,
            ["QUISTA KIDZ 200GM (C", "QUISTA DN 400G(MILK"],
        )


class TestValueTotalDigitRestore(unittest.TestCase):
    def test_keeps_fuller_opening_when_split_read_matches_other_money(self):
        items = [
            {
                "product_name": "TOTAL (Value IN Rs.)",
                "opening_value": 27717.25,
                "receipts_value": 51174.11,
                "sales_value": 115953.98,
                "extra": {},
            }
        ]
        raw = {
            "tables": [
                {
                    "rows": [
                        {
                            "cells": [
                                "TOTAL (Value IN Rs.)",
                                "null",
                                "null",
                                "null",
                                "277173.25",
                                "null",
                                "51174.11",
                                "null",
                                "null",
                                "115953.98",
                            ]
                        }
                    ]
                }
            ]
        }
        self.assertTrue(_adopt_longer_printed_value_total(items, raw))
        self.assertEqual(items[0]["opening_value"], 277173.25)
        self.assertEqual(items[0]["extra"]["opening_value"], 277173.25)

    def test_leaves_a_different_footer_alone(self):
        items = [
            {
                "product_name": "TOTAL (Value IN Rs.)",
                "opening_value": 1000.00,
                "receipts_value": 10.00,
                "sales_value": 20.00,
                "extra": {},
            }
        ]
        raw = {
            "tables": [
                {
                    "rows": [
                        {
                            "cells": [
                                "TOTAL (Value IN Rs.)",
                                "10000.00",
                                "99.00",
                                "20.00",
                            ]
                        }
                    ]
                }
            ]
        }
        self.assertFalse(_adopt_longer_printed_value_total(items, raw))
        self.assertEqual(items[0]["opening_value"], 1000.00)


if __name__ == "__main__":
    unittest.main()

"""Opeing Stock | L.M.S. | Purc. Retrun | SALES QTY | SALES Free | Closing QTY.

Vision truncates headers and left-shifts SALES QTY into the blank Purc cell.
Also RATE×SALES QTY → sales_value and Items: N / TOTAL VALUE footer peel.
"""

from __future__ import annotations

import unittest

from services.stock_vision_table import (
    _column_map_item_pack_free_return,
    _extend_or_merge_vision_totals,
    _fill_sales_value_from_rate_times_qty,
    _is_items_count_footer_name,
    _is_vision_total_row_name,
    _promote_printed_total_row_money,
    _remap_items_or_total_value_rate_slot_money,
    _repair_purc_return_holds_sales_qty,
    map_vision_table,
)


class PurcReturnHoldsSalesQtyTests(unittest.TestCase):
    def test_moves_pret_to_sales_when_identity_balances(self):
        item = {
            "product_name": "BONNISAN DROP 30ML",
            "opening_qty": 159.0,
            "purchase_qty": 0.0,
            "sales_qty": 0.0,
            "purchase_return_qty": 34.0,
            "closing_qty": 125.0,
            "extra": {
                "field_source": {
                    "opening_qty": "printed",
                    "sales_qty": "missing",
                    "purchase_return_qty": "printed",
                    "closing_qty": "printed",
                }
            },
        }
        self.assertTrue(_repair_purc_return_holds_sales_qty(item))
        self.assertEqual(item["sales_qty"], 0.0)
        self.assertEqual(item["purchase_return_qty"], 34.0)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "purc_return_holds_sales_qty"
        )
        self.assertEqual(cand["fields"]["sales_qty"], 34.0)

    def test_does_not_steal_real_purchase_return(self):
        # open 100 + pur 0 - pret 5 = 95 != closing 90 (and sales already 10)
        item = {
            "product_name": "X",
            "opening_qty": 100.0,
            "purchase_qty": 0.0,
            "sales_qty": 10.0,
            "purchase_return_qty": 5.0,
            "closing_qty": 85.0,
            "extra": {"field_source": {}},
        }
        self.assertFalse(_repair_purc_return_holds_sales_qty(item))
        self.assertEqual(item["sales_qty"], 10.0)
        self.assertEqual(item["purchase_return_qty"], 5.0)


class OpeingLmsNotItemPackFreeReturnTests(unittest.TestCase):
    def test_rate_lms_sales_free_is_not_item_pack_free_return(self):
        cols = [
            {"header_text": "PRODUCT NAME & PACKING", "canonical": "product_name"},
            {"header_text": "RATE", "canonical": "rate"},
            {"header_text": "Opeing Stock", "canonical": "opening_qty"},
            {"header_text": "Purchase QTY", "canonical": "purchase_qty"},
            {"header_text": "Sales Return", "canonical": "sales_return_qty"},
            {"header_text": "L.M.S. QTY", "canonical": "lms"},
            {"header_text": "Purc. Retrun", "canonical": "purchase_return_qty"},
            {"header_text": "SALES QTY", "canonical": "sales_qty"},
            {"header_text": "SALES Free", "canonical": "free_out_qty"},
            {"header_text": "Closing QTY", "canonical": "closing_qty"},
        ]
        self.assertFalse(_column_map_item_pack_free_return(cols))


class RateTimesSalesQtyValueTests(unittest.TestCase):
    _COLS = [
        {"header_text": "PRODUCT NAME & PACKING", "canonical": "product_name"},
        {"header_text": "RATE", "canonical": "rate"},
        {"header_text": "Opeing Stock", "canonical": "opening_qty"},
        {"header_text": "SALES QTY", "canonical": "sales_qty"},
        {"header_text": "Closing QTY", "canonical": "closing_qty"},
    ]

    def test_fills_sales_value_from_rate_times_qty(self):
        item = {
            "product_name": "BONNISAN DROP 30ML",
            "sales_qty": 34.0,
            "sales_value": 0.0,
            "extra": {
                "unit_rate": 72.5,
                "field_source": {"sales_qty": "printed", "rate": "printed"},
            },
        }
        self.assertTrue(
            _fill_sales_value_from_rate_times_qty(item, columns=self._COLS)
        )
        self.assertEqual(item["sales_value"], 0.0)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "sales_value_from_rate_qty"
        )
        self.assertEqual(cand["fields"]["sales_value"], 2465.0)

    def test_skips_when_sales_value_column_mapped(self):
        cols = self._COLS + [
            {"header_text": "Sale Value", "canonical": "sales_value"},
        ]
        item = {
            "product_name": "X",
            "sales_qty": 10.0,
            "sales_value": 0.0,
            "extra": {"unit_rate": 5.0, "field_source": {}},
        }
        self.assertFalse(_fill_sales_value_from_rate_times_qty(item, columns=cols))
        self.assertEqual(item["sales_value"], 0.0)


class ItemsTotalValueFooterTests(unittest.TestCase):
    def test_items_count_is_total_row_name(self):
        self.assertTrue(_is_items_count_footer_name("Items : 50"))
        self.assertTrue(_is_vision_total_row_name("Items:50"))
        self.assertFalse(_is_items_count_footer_name("ITEMS OF STOCK"))

    def test_rate_slot_total_value_is_not_sales_value(self):
        row = {
            "product_name": "Items : 50",
            "opening_qty": 628000.0,
            "sales_qty": 228606.0,
            "closing_qty": 488979.27,
            "sales_value": None,
            "closing_value": None,
        }
        self.assertTrue(_remap_items_or_total_value_rate_slot_money(row))
        # RATE-column TOTAL VALUE IN Rs. stays off sales_value.
        self.assertIsNone(row.get("sales_value"))
        self.assertEqual(row["extra"]["total_value"], 628000.0)
        self.assertEqual(row["extra"]["total_value_source"], "rate_column_total_value")
        self.assertIsNone(row["opening_qty"])
        self.assertEqual(row["closing_value"], 488979.27)
        self.assertIsNone(row["closing_qty"])
        self.assertEqual(row["sales_qty"], 228606.0)

    def test_incomplete_items_footer_does_not_promote_sales_qty_as_money(self):
        from services.stock_vision_table import _remap_total_values_money_parked_in_qty

        # Live Vision often drops TOTAL VALUE / opening and leaves LMS/SALES digits.
        row = {
            "product_name": "Items: 50",
            "opening_qty": None,
            "sales_qty": 227800.0,
            "closing_qty": 228606.0,
            "sales_value": None,
            "closing_value": None,
        }
        _remap_total_values_money_parked_in_qty(row)
        self.assertIsNone(row.get("sales_value"))
        self.assertEqual(row["sales_qty"], 227800.0)
        self.assertIsNone(row.get("closing_value"))
        self.assertEqual(row["closing_qty"], 228606.0)

    def test_richer_items_footer_replaces_truncated_one(self):
        totals = [
            {
                "product_name": "Items: 50",
                "sales_qty": 227800.0,
                "closing_qty": 228606.0,
                "sales_value": 0.0,
                "closing_value": 0.0,
                "extra": {
                    "vision_raw_cells": [
                        "Items: 50",
                        None,
                        None,
                        None,
                        None,
                        "68",
                        None,
                        "227800",
                        "0",
                        "228606",
                    ]
                },
            }
        ]
        rich = {
            "product_name": "Items : 50",
            "opening_qty": 628000.0,
            "sales_qty": 228606.0,
            "closing_qty": 488979.27,
            "sales_value": None,
            "closing_value": None,
            "extra": {
                "vision_raw_cells": [
                    "Items : 50",
                    "",
                    "628000",
                    "89517",
                    "68",
                    "227800",
                    "0",
                    "228606",
                    "",
                    "488979.27",
                ]
            },
        }
        _remap_items_or_total_value_rate_slot_money(rich)
        _extend_or_merge_vision_totals(totals, [rich])
        self.assertEqual(len(totals), 1)
        self.assertEqual(totals[0]["extra"]["total_value"], 628000.0)
        self.assertEqual(totals[0]["closing_value"], 488979.27)
        self.assertTrue(totals[0].get("sales_value") in (None, "", 0, 0.0))

    def test_promote_items_footer_into_totals(self):
        totals: dict = {"sales_value": None, "closing_value": None, "extra": {}}
        rows = [
            {
                "product_name": "Items : 50",
                "opening_qty": 628000.0,
                "sales_qty": 228606.0,
                "closing_qty": 488979.27,
                "sales_value": None,
                "closing_value": None,
            }
        ]
        promoted = _promote_printed_total_row_money(totals, rows)
        self.assertNotIn("sales_value", promoted)
        self.assertTrue(
            totals.get("sales_value") in (None, "", 0, 0.0)
        )
        self.assertEqual(totals["closing_value"], 488979.27)
        self.assertEqual(totals["extra"]["total_value"], 628000.0)
        self.assertEqual(
            totals["extra"]["total_value_source"], "rate_column_total_value"
        )
        self.assertIn("total_value", promoted)

    def test_map_vision_rate_sales_derives_value_and_peels_items(self):
        headers = [
            "PRODUCT NAME & PACKING",
            "RATE",
            "Opeing Stock",
            "Purchase QTY",
            "Sales Return",
            "L.M.S. QTY",
            "Purc. Retrun",
            "SALES QTY",
            "SALES Free",
            "Closing QTY",
        ]
        n = len(headers)
        table = {
            "header_rows": [
                [
                    {
                        "text": h,
                        "col_index": i,
                        "x_center": (i + 0.5) / n,
                    }
                    for i, h in enumerate(headers)
                ]
            ],
            "column_count": n,
            "rows": [
                {
                    "row_index": 0,
                    "cells": [
                        "BONNISAN DROP 30ML",
                        "72.5",
                        "159",
                        "0",
                        "0",
                        "40",
                        "",
                        "34",
                        "0",
                        "125",
                    ],
                    "is_total_row": False,
                },
                {
                    "row_index": 1,
                    "cells": [
                        "Items : 50",
                        "",
                        "628000",
                        "89517",
                        "68",
                        "227800",
                        "0",
                        "228606",
                        "",
                        "488979.27",
                    ],
                    "is_total_row": True,
                },
            ],
            "unreadable_cells": [],
        }
        mapped = map_vision_table(table, request_id="rate-sv-items")
        self.assertNotIn("STRUCTURAL_ERROR", mapped.get("errors") or [])
        self.assertEqual(len(mapped["line_items"]), 1)
        item = mapped["line_items"][0]
        self.assertEqual(item["sales_qty"], 34.0)
        self.assertTrue(item.get("sales_value") in (None, "", 0, 0.0))
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "sales_value_from_rate_qty"
        )
        self.assertEqual(cand["fields"]["sales_value"], 2465.0)
        self.assertNotEqual(
            (item["extra"].get("field_source") or {}).get("sales_value"),
            "derived",
        )
        self.assertTrue(mapped["totals_rows"])
        tot = mapped["totals_rows"][0]
        self.assertTrue(tot.get("sales_value") in (None, "", 0, 0.0))
        self.assertEqual(tot["extra"]["total_value"], 628000.0)
        self.assertEqual(tot["closing_value"], 488979.27)


if __name__ == "__main__":
    unittest.main()

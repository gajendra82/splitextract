"""Regression tests for 13-col Group Wise OpValue photo (1000254198.jpg)."""

from __future__ import annotations

import io
import unittest

from PIL import Image


class GroupWiseFooterQtyAndPackStripTests(unittest.TestCase):
    def test_vt_packing_shift_does_not_corrupt_reconciled_pack_column_row(self):
        from services.sales_statement_extractor import _repair_vt_packing_shift

        result = {
            "line_items": [
                {
                    "product_name": "EVECARE SYP 400ML",
                    "packing": "400ML",
                    "opening_qty": 20.0,
                    "opening_value": 4419.8,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "sales_value": 0.0,
                    "closing_qty": 20.0,
                    "closing_value": 4419.8,
                    "extra": {
                        "purchase_value": 0.0,
                        "vision_raw_cells": [
                            "EVECARE SYP 400ML",
                            "400ML",
                            "20",
                            "4,419.80",
                            "0",
                            "0",
                            "0.00",
                            None,
                            "0",
                            "0",
                            "0.00",
                            "20",
                            "4,419.80",
                        ],
                    },
                }
            ],
            "totals": {
                "extra": {
                    "column_map": [
                        {"col_index": 0, "header_text": "Product Name", "canonical": "product_name"},
                        {"col_index": 1, "header_text": "Strength", "canonical": "pack"},
                        {"col_index": 2, "header_text": "Op.", "canonical": "opening_qty"},
                        {"col_index": 3, "header_text": "OpValue", "canonical": "opening_value"},
                        {"col_index": 4, "header_text": "Purchase", "canonical": "purchase_qty"},
                        {"col_index": 5, "header_text": "Purchase", "canonical": "free_in_qty"},
                        {"col_index": 6, "header_text": "Purchase", "canonical": "purchase_value"},
                        {"col_index": 7, "header_text": "Purchase Rtn. Qty", "canonical": "purchase_return_qty"},
                        {"col_index": 8, "header_text": "Sales", "canonical": "sales_qty"},
                        {"col_index": 9, "header_text": "Sales", "canonical": "free_out_qty"},
                        {"col_index": 10, "header_text": "Sales", "canonical": "sales_value"},
                        {"col_index": 11, "header_text": "Cl.Stock", "canonical": "closing_qty"},
                        {"col_index": 12, "header_text": "Cl.Value", "canonical": "closing_value"},
                    ]
                }
            },
        }
        changed = _repair_vt_packing_shift(result)
        self.assertFalse(changed)
        it = result["line_items"][0]
        self.assertEqual(it["opening_qty"], 20.0)
        self.assertEqual(it["closing_qty"], 20.0)

    def test_group_wise_blank_total_recovers_sales_in_free_out(self):
        from services.stock_vision_table import map_vision_table

        table = {
            "tables": [
                {
                    "column_count": 12,
                    "header_rows": [
                        [
                            {"col_index": 0, "text": "Product Name"},
                            {"col_index": 1, "text": "Strength"},
                            {"col_index": 2, "text": "Op."},
                            {"col_index": 3, "text": "OpValue"},
                            {"col_index": 4, "text": "Purchase"},
                            {"col_index": 5, "text": "Purchase"},
                            {"col_index": 6, "text": "Purchase"},
                            {"col_index": 7, "text": "Sales"},
                            {"col_index": 8, "text": "Sales"},
                            {"col_index": 9, "text": "Sales"},
                            {"col_index": 10, "text": "Cl.Stock"},
                            {"col_index": 11, "text": "Cl.Value"},
                        ],
                        [
                            {"col_index": 2, "text": "Stock"},
                            {"col_index": 4, "text": "Qty"},
                            {"col_index": 5, "text": "Free"},
                            {"col_index": 6, "text": "Value"},
                            {"col_index": 7, "text": "Qty"},
                            {"col_index": 8, "text": "Free"},
                            {"col_index": 9, "text": "Value"},
                            {"col_index": 10, "text": "As On"},
                        ],
                    ],
                    "rows": [
                        {
                            "row_index": 0,
                            "is_total_row": False,
                            "cells": [
                                "ABANA TAB",
                                "1 60'S",
                                "622",
                                "96,572.01",
                                "425",
                                "0",
                                "63,665.65",
                                "0",
                                "289",
                                "47,544.40",
                                "758",
                                "118,939.54",
                            ],
                        },
                        {
                            "row_index": 1,
                            "is_total_row": True,
                            "cells": [
                                "",
                                "",
                                "622",
                                "96,572.01",
                                "425",
                                "0",
                                "63,665.65",
                                "0",
                                "289",
                                "47,544.40",
                                "758",
                                "118,939.54",
                            ],
                        },
                    ],
                }
            ]
        }
        mapped = map_vision_table(table)
        tots = mapped.get("totals_rows") or []
        self.assertEqual(len(tots), 1)
        self.assertEqual(tots[0]["receipts_qty"], 425.0)
        self.assertEqual(tots[0]["sales_qty"], 289.0)
        self.assertEqual(tots[0]["sales_value"], 47544.40)
        self.assertEqual(tots[0]["closing_value"], 118939.54)

    def test_crop_header_plus_footer_band_stacks_cleanly(self):
        from services.stock_vision_table import _crop_header_plus_footer_band

        im = Image.new("RGB", (1200, 1600), color=(255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90)
        out = _crop_header_plus_footer_band(
            buf.getvalue(),
            [{"extra": {"y_center": 0.20}}, {"extra": {"y_center": 0.90}}],
        )
        with Image.open(io.BytesIO(out)) as crop_im:
            self.assertGreaterEqual(crop_im.size[0], 1200)
            self.assertLess(crop_im.size[1], 1600 * 2)

    def test_header_ocr_enrich_fills_group_wise_sales_title(self):
        from services.sales_statement_extractor import _enrich_stock_statement_header_from_ocr

        res = {"stockist_name": "Meera Medical Agencies", "company_name": None, "report_title": None}
        _enrich_stock_statement_header_from_ocr(
            res,
            "Meera Medical Agencies\nNear Satyam Cinema,Ghordaghat Chowk\nGroup Wise Sales (From 01/10/2026 UpTo 31/10/2026)",
        )
        self.assertEqual(res["report_title"], "Group Wise Sales")


if __name__ == "__main__":
    unittest.main()

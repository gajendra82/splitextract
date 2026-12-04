"""Regression tests for Profitmaker 10-col ORIC Qty+Amt photo extraction (67.jpg)."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from PIL import Image


def _make_blank_jpeg_bytes(w: int = 1200, h: int = 1600) -> bytes:
    im = Image.new("RGB", (w, h), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _oric_10col_column_map():
    return [
        {"col_index": 0, "header_text": "NO", "canonical": "product_code", "is_value": False},
        {"col_index": 1, "header_text": "PRODUCT / COMPANY", "canonical": "product_name", "is_value": False},
        {"col_index": 2, "header_text": "OP QTY", "canonical": "opening_qty", "is_value": False},
        {"col_index": 3, "header_text": "OP AMT", "canonical": "opening_value", "is_value": True},
        {"col_index": 4, "header_text": "PUR QTY", "canonical": "purchase_qty", "is_value": False},
        {"col_index": 5, "header_text": "PUR AMT", "canonical": "purchase_value", "is_value": True},
        {"col_index": 6, "header_text": "SALE QTY", "canonical": "sales_qty", "is_value": False},
        {"col_index": 7, "header_text": "SALE AMT", "canonical": "sales_value", "is_value": True},
        {"col_index": 8, "header_text": "CLOSING QTY", "canonical": "closing_qty", "is_value": False},
        {"col_index": 9, "header_text": "CLOSING AMT", "canonical": "closing_value", "is_value": True},
    ]


class OricQtyValue67JpgRegressionTests(unittest.TestCase):
    def test_detect_qty_value_column_shift_flags_orphan_purchase_value(self):
        from services.stock_vision_table import _detect_qty_value_column_shift_indices

        col_map = _oric_10col_column_map()
        items = [
            {
                "product_name": "ABANA TABLETS",
                "opening_qty": 0.0,
                "opening_value": 0.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 0.0,
                "closing_value": 0.0,
                "extra": {"purchase_value": None},
            },
            {
                "product_name": "CYSTONE TABLET",
                "opening_qty": 6.0,
                "opening_value": 984.78,
                "receipts_qty": 100.0,
                "sales_qty": 11.0,
                "sales_value": 2036.54,
                "closing_qty": 95.0,
                "closing_value": 15592.35,
                "extra": {"opening_value": 984.78, "purchase_value": 16413.0},
            },
            {
                "product_name": "LIV.52 DROP",
                "opening_qty": 15.0,
                "opening_value": 0.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 15.0,
                "closing_value": 2036.4,
                "extra": {"opening_value": 0.0, "purchase_value": 2036.4},
            },
            {
                # Vertical row-bleed orphan: OP & CL already have values, but
                # 0-qty PUR & SALE stole 24 / 2651.52 from adjacent LIV.52 DROPS.
                "product_name": "LIV.52 DROP VERT",
                "opening_qty": 15.0,
                "opening_value": 2036.4,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 2651.52,
                "closing_qty": 15.0,
                "closing_value": 2036.4,
                "extra": {"opening_value": 2036.4, "purchase_value": 24.0},
            },
        ]
        self.assertEqual(_detect_qty_value_column_shift_indices(items, col_map), [2, 3])

    def test_sparse_oric_qty_value_not_stamped_opbal_qty_only(self):
        from services.stock_native_resolver import result_looks_like_opbal_qty_only

        zero_row = lambda idx: {  # noqa: E731
            "product_name": f"SKU {idx}",
            "opening_qty": 0.0,
            "opening_value": 0.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "sales_value": 0.0,
            "closing_qty": 0.0,
            "closing_value": 0.0,
            "extra": {},
        }
        items = [zero_row(i) for i in range(38)] + [
            {
                "product_name": "CONFIDO TABLETS",
                "opening_qty": 122.0,
                "opening_value": 21012.06,
                "receipts_qty": 0.0,
                "sales_qty": 3.0,
                "sales_value": 422.79,
                "closing_qty": 119.0,
                "closing_value": 20495.37,
                "extra": {},
            },
            {
                "product_name": "CYSTONE TABLET",
                "opening_qty": 6.0,
                "opening_value": 984.78,
                "receipts_qty": 100.0,
                "sales_qty": 11.0,
                "sales_value": 2036.54,
                "closing_qty": 95.0,
                "closing_value": 15592.35,
                "extra": {},
            },
            {
                "product_name": "LIV.52 DROP",
                "opening_qty": 15.0,
                "opening_value": 2036.4,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 15.0,
                "closing_value": 2036.4,
                "extra": {},
            },
            {
                "product_name": "LIV.52 DROPS",
                "opening_qty": 102.0,
                "opening_value": 9989.88,
                "receipts_qty": 0.0,
                "sales_qty": 24.0,
                "sales_value": 2651.52,
                "closing_qty": 78.0,
                "closing_value": 7639.32,
                "extra": {},
            },
        ]
        result = {
            "line_items": items,
            "totals": {
                "sales_value": 5110.85,
                "closing_value": 45763.44,
                "extra": {"column_map": _oric_10col_column_map()},
            },
        }
        self.assertFalse(result_looks_like_opbal_qty_only(result))

    def test_oric_amt_chrome_excluded_from_ssa_dump(self):
        from services.sales_statement_extractor import (
            _peek_suggests_ssa_qty_value,
            _ssa_dump_phone_photo_candidate,
            _text_looks_like_op_amt_pur_amt_sale_closing_chrome,
        )

        peek = (
            "Sales && Stock Statement Company [Detail]\n"
            "NO PRODUCT / COMPANY OP QTY OP AMT PUR QTY PUR AMT SALE QTY SALE AMT CLOSING QTY CLOSING AMT\n"
            "HIMALAYA [1334]\n"
            "1470 ABANA TABLETS 60'S 0 0 0 0\n"
        )
        raw = _make_blank_jpeg_bytes(1200, 1600)
        self.assertTrue(_text_looks_like_op_amt_pur_amt_sale_closing_chrome(peek))
        self.assertFalse(_ssa_dump_phone_photo_candidate(raw, peek))
        self.assertFalse(_peek_suggests_ssa_qty_value(peek))

        ssa_analysis = (
            "STOCK & SALES ANALYSIS\n"
            "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
            "QTY VALUE QTY VALUE\n"
        )
        self.assertFalse(_text_looks_like_op_amt_pur_amt_sale_closing_chrome(ssa_analysis))

    def test_header_ocr_enrich_extracts_himalaya_bracket_code(self):
        from services.sales_statement_extractor import _enrich_stock_statement_header_from_ocr

        res = {"stockist_name": None, "company_name": None}
        _enrich_stock_statement_header_from_ocr(
            res,
            "Sales && Stock Statement Company [Detail] From : 01/10/26 To 27/10/26\nHIMALAYA [1334]\n1470 ABANA TABLETS",
        )
        self.assertEqual(res["company_name"], "HIMALAYA [1334]")

    def test_collapsed_sale_into_closing_rejects_identity_worsening(self):
        from services.stock_vision_table import _repair_collapsed_sale_into_closing

        item = {
            "product_name": "LIV.52 DROPS",
            "opening_qty": 102.0,
            "opening_value": 9989.88,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "sales_value": 0.0,
            "closing_qty": 78.0,
            "closing_value": 9989.88,
            "extra": {
                "field_source": {
                    "opening_qty": "printed",
                    "opening_value": "printed",
                    "purchase_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "closing_qty": "printed",
                    "closing_value": "printed",
                },
                "vision_column_headers": [c["header_text"] for c in _oric_10col_column_map()],
                "physical_cells": {str(i): "0" for i in range(10)},
            },
        }
        self.assertFalse(_repair_collapsed_sale_into_closing(item))
        self.assertEqual(item["sales_qty"], 0.0)

    def test_composite_focused_recovery_crop_emits_single_image(self):
        from services.stock_vision_table import crop_ssa_focused_recovery_bands

        raw = _make_blank_jpeg_bytes(1200, 1600)
        flagged = [
            {"list_index": 11, "product_name": "CONFIDO TABLETS", "y_center": 0.35, "first_row_y": 0.18},
            {"list_index": 14, "product_name": "CYSTONE TABLET", "y_center": 0.39, "first_row_y": 0.18},
            {"list_index": 40, "product_name": "LIV.52 DROP", "y_center": 0.73, "first_row_y": 0.18},
            {"list_index": 41, "product_name": "LIV.52 DROPS", "y_center": 0.75, "first_row_y": 0.18},
        ]
        with patch("services.stock_vision_table._anchor_recovery_y_centers_from_ocr", return_value={}):
            crops = crop_ssa_focused_recovery_bands(raw, flagged)
        self.assertEqual(len(crops), 1)


if __name__ == "__main__":
    unittest.main()

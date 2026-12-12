"""OCR echo drop and budgeted multipage SSA continuation."""

from __future__ import annotations

import unittest
from unittest import mock

from services.sales_statement_extractor import (
    _ssa_oric_drop_echo_rows,
    _ssa_oric_find_near_dup_key,
)
from services.stock_multipage import extract_multipage_image_stock_statement


def _row(name, opening, receipts, sales, closing):
    return {
        "product_name": name,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
    }


class OricEchoRowTests(unittest.TestCase):
    def test_near_name_with_the_same_qtys_is_one_row(self):
        kept = _ssa_oric_drop_echo_rows(
            [
                _row("SHALAKHI", 10, 2, 4, 8),
                _row("SHALAKHX", 10, 2, 4, 8),
                _row("LIV 52 TAB", 5, 0, 1, 4),
            ]
        )
        names = [item["product_name"] for item in kept]
        self.assertEqual(names, ["SHALAKHI", "LIV 52 TAB"])

    def test_different_qty_keeps_both_names(self):
        kept = _ssa_oric_drop_echo_rows(
            [
                _row("PILEX TAB", 10, 0, 4, 6),
                _row("PILEX CAP", 10, 0, 1, 9),
            ]
        )
        self.assertEqual(len(kept), 2)

    def test_prefix_name_with_the_same_qtys_merges(self):
        kept = {
            "pilex tab|1": _row("PILEX TAB", 334, -3, 134, 197),
        }
        dup = _row("PILEX TAB L*1 STR", 334, -3, 134, 197)
        self.assertEqual(_ssa_oric_find_near_dup_key(kept, dup), "pilex tab|1")


class MultipageSsaContinuationTests(unittest.TestCase):
    def test_closed_budget_does_not_call_vision(self):
        calls = {"parse": 0}

        def _parse(file_bytes, filename, ext):
            calls["parse"] += 1
            return {
                "line_items": [_row("ABANA TAB", 1, 0, 0, 1)],
                "totals": {
                    "extra": {"extraction_method": "ssa_qty_value_vision"}
                },
            }

        with mock.patch(
            "services.stock_multipage.is_valid_stock_page_image",
            return_value=True,
        ), mock.patch(
            "services.sales_statement_extractor._sales_gemini_budget_open",
            return_value=False,
        ), mock.patch(
            "services.sales_statement_extractor._extract_ssa_qty_value_vision",
        ) as vision, mock.patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value="product rows only",
        ):
            extract_multipage_image_stock_statement(
                [("page-1.jpg", b"one"), ("page-2.jpg", b"two")],
                parse_image_fn=_parse,
            )
        vision.assert_not_called()
        self.assertEqual(calls["parse"], 2)


if __name__ == "__main__":
    unittest.main()

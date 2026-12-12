"""Priority A: fill missing totals, keep printed line quantities."""

from __future__ import annotations

import unittest
from unittest import mock

from services.sales_statement_extractor import (
    _parse_saleable_stock_report,
    _ssa_qty_value_drop_page_break_total,
)
from services.stock_image_vision import normalize_stock_gemini_extraction
from services.stock_native_resolver import (
    _fill_company_stock_statement_totals,
    _footer_totals_from_page_results,
    _parse_company_stock_statement_labeled_footer,
)


_COMPANY = """
Stock Statement for Company: HIMALYA WELLNESS CO.
Total Amount : 144056 83341 276 227675 50833 7566 Stock Value:Rs. 174674.22
Total Quantity : 1311.76 562.00 3.00 1876.76 362.00 59.00 Stock Qt.: 1455.76
"""


class CompanyStockFooterTests(unittest.TestCase):
    def test_labeled_footer_reads_printed_amounts(self):
        found = _parse_company_stock_statement_labeled_footer(_COMPANY)
        self.assertEqual(found.get("closing_value"), 174674.22)
        self.assertEqual(found.get("closing_qty"), 1455.76)
        self.assertEqual(found.get("sales_value"), 50833.0)
        self.assertEqual(found.get("sales_qty"), 362.0)

    def test_fills_missing_totals_and_leaves_printed_ones(self):
        result = {
            "line_items": [
                {"product_name": "ASHWAGANDHA TAB", "sales_qty": 30.0}
            ],
            "totals": {
                "sales_value": 99.0,
                "extra": {},
            },
        }
        self.assertTrue(_fill_company_stock_statement_totals(result, _COMPANY))
        self.assertEqual(result["totals"]["sales_value"], 99.0)
        self.assertEqual(result["totals"]["closing_value"], 174674.22)
        self.assertEqual(result["totals"]["closing_qty"], 1455.76)
        self.assertEqual(result["line_items"][0]["sales_qty"], 30.0)
        self.assertNotIn("sales_value", result["line_items"][0])

    def test_stock_qt_is_not_closing_value(self):
        headers = [
            {"text": "Product Name", "x_center": 0.12, "col_index": 0},
            {"text": "unit", "x_center": 0.30, "col_index": 1},
            {"text": "Opening Stock", "x_center": 0.38, "col_index": 2},
            {"text": "Purchase Quantity", "x_center": 0.45, "col_index": 3},
            {"text": "Sale Return", "x_center": 0.52, "col_index": 4},
            {"text": "Total Receipt", "x_center": 0.58, "col_index": 5},
            {"text": "Sale Quantity", "x_center": 0.65, "col_index": 6},
            {"text": "Purchase Return", "x_center": 0.71, "col_index": 7},
            {"text": "Closing Stock", "x_center": 0.79, "col_index": 8},
            {"text": "Purchase Cost", "x_center": 0.86, "col_index": 9},
            {"text": "Stock Value", "x_center": 0.94, "col_index": 10},
        ]

        def _tok(text, x):
            return {"text": text, "x": x, "x0": x, "x1": x}

        qty_row = [
            _tok("Total Quantity", 0.12),
            _tok(":", 0.20),
            _tok("1311.76", 0.38),
            _tok("562.00", 0.45),
            _tok("3.00", 0.52),
            _tok("1876.76", 0.58),
            _tok("362.00", 0.65),
            _tok("59.00", 0.71),
            _tok("Stock Qt.:", 0.86),
            _tok("1455.76", 0.94),
        ]
        footer = _footer_totals_from_page_results(
            [{"header_cells": headers, "data_rows": [qty_row]}]
        )
        self.assertIsNone(footer.get("closing_value"))
        self.assertEqual(footer.get("closing_qty"), 1455.76)


class SaleableGrandTotalTests(unittest.TestCase):
    def test_store_letterhead_keeps_printed_negative_qty(self):
        text = (
            "SHYAM MEDICAL STORE\n"
            "(From 01/10/2026 To 31/10/2026)\n"
            "Saleable Stock Report\n"
            "Particular |Packing| |        Opn|        Rec|      Issue|        Bal\n"
            "KOFLET EX SYP             |100 ML | |     -10.00|         ——|         ——|     -10.00\n"
            "Grand Total               |       | |    1240.00|    2096.00|    2212.00|    1124.00\n"
            "                          |       |A|  136356.10|  282494.29|  300113.08|  137504.02\n"
        )
        result = _parse_saleable_stock_report(text, "store.pdf", "pdf")
        self.assertEqual(result.get("stockist_name"), "SHYAM MEDICAL STORE")
        row = result["line_items"][0]
        self.assertEqual(row["opening_qty"], -10.0)
        self.assertEqual(row["sales_qty"], 0.0)
        self.assertEqual(row["closing_qty"], -10.0)
        self.assertEqual(result["totals"]["sales_value"], 300113.08)
        self.assertEqual(result["totals"]["closing_value"], 137504.02)
        self.assertEqual(result["totals"]["extra"]["closing_qty"], 1124.0)


class PageBreakTotalTests(unittest.TestCase):
    def _result(self):
        return {
            "line_items": [
                {"product_name": "LIV 52", "sales_qty": 4.0, "opening_qty": 12.0},
                {"product_name": "BONNISAN", "sales_qty": 2.0, "opening_qty": 8.0},
                {"product_name": "KOFLET", "sales_qty": 1.0, "opening_qty": 5.0},
            ],
            "totals": {"sales_value": 99999.0, "closing_value": 88888.0, "extra": {}},
        }

    def test_clears_only_sole_mismatch_with_continued_marker(self):
        result = self._result()
        signals = {"soft_reasons": ["header_total_mismatch"]}
        with mock.patch(
            "services.stock_direct_vision._detail_op_qty_val_alignment_signals",
            return_value=signals,
        ), mock.patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value="Continued ..2",
        ) as ocr:
            self.assertTrue(
                _ssa_qty_value_drop_page_break_total(result, b"jpeg-bytes")
            )
        ocr.assert_called_once()
        self.assertIsNone(result["totals"]["sales_value"])
        self.assertIsNone(result["totals"]["closing_value"])
        self.assertTrue(result["totals"]["extra"]["page_break_total_cleared"])
        self.assertEqual(result["line_items"][0]["sales_qty"], 4.0)

    def test_keeps_total_without_explicit_continuation_digit(self):
        result = self._result()
        signals = {"soft_reasons": ["header_total_mismatch"]}
        with mock.patch(
            "services.stock_direct_vision._detail_op_qty_val_alignment_signals",
            return_value=signals,
        ), mock.patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value="Continued",
        ):
            self.assertFalse(
                _ssa_qty_value_drop_page_break_total(result, b"jpeg-bytes")
            )
        self.assertEqual(result["totals"]["sales_value"], 99999.0)

    def test_keeps_total_when_another_soft_reason_is_present(self):
        result = self._result()
        signals = {
            "soft_reasons": ["header_total_mismatch", "sl_no_row_count_mismatch"]
        }
        with mock.patch(
            "services.stock_direct_vision._detail_op_qty_val_alignment_signals",
            return_value=signals,
        ), mock.patch(
            "services.sales_statement_extractor._ocr_image_to_text",
        ) as ocr:
            self.assertFalse(
                _ssa_qty_value_drop_page_break_total(result, b"jpeg-bytes")
            )
        ocr.assert_not_called()
        self.assertEqual(result["totals"]["closing_value"], 88888.0)


class TotalStockStampTests(unittest.TestCase):
    def test_promotes_printed_total_stock_without_zero_movement(self):
        raw = {
            "report_title": "CLOSING STOCK AS ON 31/10/2026",
            "detected_columns": [
                {"header": "Description", "semantic": "product_name"},
                {"header": "Total Stock", "semantic": "closing_qty"},
            ],
            "line_items": [
                {
                    "product_name": "GASEX TAB",
                    "opening_qty": 0,
                    "sales_qty": 0,
                    "sales_value": 0,
                    "closing_qty": None,
                    "extra": {"total_stock": 666},
                },
                {"product_name": "Grand Total", "closing_qty": 1447},
                {
                    "product_name": "TENTEX ROYAL CAP",
                    "opening_qty": 0,
                    "closing_qty": 208,
                },
            ],
            "totals": {"extra": {"closing_qty": 1447}},
        }
        out = normalize_stock_gemini_extraction(raw, "as-on.jpg", ".jpg")
        names = [i["product_name"] for i in out["line_items"]]
        self.assertEqual(names, ["GASEX TAB", "TENTEX ROYAL CAP"])
        gasex = out["line_items"][0]
        self.assertEqual(gasex["closing_qty"], 666.0)
        self.assertIsNone(gasex["opening_qty"])
        self.assertIsNone(gasex["sales_qty"])
        self.assertIsNone(gasex["sales_value"])
        self.assertEqual(
            gasex["extra"]["field_source"]["sales_qty"], "missing"
        )
        self.assertEqual(
            gasex["extra"]["field_source"]["closing_qty"], "printed"
        )
        extra = out["totals"]["extra"]
        self.assertEqual(extra.get("closing_qty"), 1447.0)
        self.assertEqual(extra.get("total_row_source"), "closing_as_on_grand_total")
        self.assertNotEqual(extra.get("closing_qty"), 874.0)

    def test_movement_headers_are_not_stamped(self):
        raw = {
            "report_title": "STOCK STATEMENT",
            "detected_columns": [
                {"header": "Product", "semantic": "product_name"},
                {"header": "Opening", "semantic": "opening_qty"},
                {"header": "Sales", "semantic": "sales_qty"},
                {"header": "Total Stock", "semantic": "closing_qty"},
            ],
            "line_items": [
                {
                    "product_name": "LIV 52",
                    "opening_qty": 10,
                    "sales_qty": 4,
                    "closing_qty": 6,
                }
            ],
        }
        out = normalize_stock_gemini_extraction(raw, "move.jpg", ".jpg")
        row = out["line_items"][0]
        self.assertEqual(row["opening_qty"], 10.0)
        self.assertEqual(row["sales_qty"], 4.0)
        self.assertEqual(row["closing_qty"], 6.0)
        self.assertNotEqual(
            out["totals"]["extra"].get("layout"),
            "closing_stock_as_on_total_stock",
        )


if __name__ == "__main__":
    unittest.main()

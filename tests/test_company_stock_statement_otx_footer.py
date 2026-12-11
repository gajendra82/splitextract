"""Stock Statement for Company: Stock Value:Rs vs Stock Qt. dual footers."""

from __future__ import annotations

import unittest

from services.stock_native_resolver import (
    _parse_company_stock_statement_labeled_footer,
    _footer_totals_from_page_results,
    _peel_duplicate_pack_from_name,
)


_PEEK = """
JAIDKA ENTERPRISES
Stock Statement for Company: HIMALYA WELLNESS CO.
Product Name unit Opening Purchase Sale Total Sale Purchase Closing Purchase Stock
Stock Quantity Return Receipt Quantity Return Stock Cost Value
ASHWAGANDHA TAB. 1*60 29 60 -- 89 30 -- 59.00 185.34 10935.06
Total Amount : 144056 83341 276 227675 50833 7566 Stock Value:Rs. 174674.22
Total Quantity : 1311.76 562.00 3.00 1876.76 362.00 59.00 Stock Qt.: 1455.76
End Of Report
"""


class CompanyStockStatementOtxFooterTests(unittest.TestCase):
    def test_stock_value_rs_not_stock_qt(self):
        found = _parse_company_stock_statement_labeled_footer(_PEEK)
        self.assertEqual(found.get("closing_value"), 174674.22)
        self.assertEqual(found.get("closing_qty"), 1455.76)

    def test_total_amount_sale_maps_to_sales_value(self):
        """Total Amount … Sale column (50833) is printed sales_value."""
        found = _parse_company_stock_statement_labeled_footer(_PEEK)
        self.assertEqual(found.get("sales_value"), 50833.0)
        self.assertEqual(found.get("opening_value"), 144056.0)
        self.assertEqual(found.get("purchase_value"), 83341.0)
        self.assertEqual(found.get("receipts_value"), 227675.0)
        self.assertEqual(found.get("sales_qty"), 362.0)

    def test_quantity_footer_does_not_steal_stock_qt_as_closing_value(self):
        """Total Quantity … Stock Qt. under Stock Value column stays qty."""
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

        def _tok(text: str, x: float) -> dict:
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
        pages = [{"header_cells": headers, "data_rows": [qty_row]}]
        footer = _footer_totals_from_page_results(pages)
        self.assertIsNone(footer.get("closing_value"))
        self.assertEqual(footer.get("closing_qty"), 1455.76)

    def test_peel_exact_unit_pack_token_from_name(self):
        item = {
            "product_name": "GASEX SUP. {ELAICHI} 1*200M",
            "packing": "1*200M",
        }
        self.assertTrue(_peel_duplicate_pack_from_name(item))
        self.assertEqual(item["product_name"], "GASEX SUP. {ELAICHI}")
        self.assertEqual(item["packing"], "1*200M")


if __name__ == "__main__":
    unittest.main()

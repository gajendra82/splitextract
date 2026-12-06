"""Closing parent band on the sales-value cell keeps the printed closing qty."""

from __future__ import annotations

import unittest

from services.stock_header_resolver import resolve_columns


def _canons(headers):
    cells = [{"text": text, "col_index": i} for i, text in enumerate(headers)]
    resolved = resolve_columns(cells)
    return [col.get("canonical") for col in resolved.get("columns") or []]


class ClosingBandOnSalesValueTests(unittest.TestCase):
    def test_arrow_closing_band_assigns_printed_sales_and_closing(self):
        headers = [
            "Product Name",
            "Packing",
            "OP",
            "<---Receipts--->",
            "Value",
            "<----",
            "<---Closing---->",
            "Qty",
            "Value",
        ]
        canons = _canons(headers)
        self.assertEqual(
            canons,
            [
                "product_name",
                "pack",
                "opening_qty",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )
        # GASEX TABS printed cells stay on those columns. 31+6600-6606=25.
        cells = [
            "GASEX TABS",
            "100'S",
            "31",
            "6600",
            "903312.0",
            "6606",
            "904043.3",
            "25",
            "3047.25",
        ]
        assigned = dict(zip(canons, cells))
        self.assertEqual(assigned["opening_qty"], "31")
        self.assertEqual(assigned["purchase_qty"], "6600")
        self.assertEqual(assigned["purchase_value"], "903312.0")
        self.assertEqual(assigned["sales_qty"], "6606")
        self.assertEqual(assigned["sales_value"], "904043.3")
        self.assertEqual(assigned["closing_qty"], "25")
        self.assertEqual(assigned["closing_value"], "3047.25")

    def test_closing_qty_header_is_not_moved(self):
        headers = [
            "Product Name",
            "Packing",
            "OP",
            "Receipts",
            "Value",
            "Sales",
            "Value",
            "Closing Qty",
            "Value",
        ]
        self.assertEqual(
            _canons(headers),
            [
                "product_name",
                "pack",
                "opening_qty",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )

    def test_closing_then_value_without_extra_qty_stays(self):
        headers = [
            "Product",
            "Pack",
            "OP",
            "Receipts",
            "Value",
            "Sales Qty",
            "Closing",
            "Value",
        ]
        canons = _canons(headers)
        self.assertEqual(canons[5], "sales_qty")
        self.assertEqual(canons[6], "closing_qty")
        self.assertEqual(canons[7], "closing_value")


if __name__ == "__main__":
    unittest.main()

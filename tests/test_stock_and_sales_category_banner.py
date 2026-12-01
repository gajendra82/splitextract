"""Stock And Sales barcode grid: category banners / Total Value are not SKUs."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _peel_named_total_products,
    _repair_barcode_sale_value_from_physical_cells,
)
from services.stock_vision_table import (
    _is_non_product_vision_row,
    _is_stock_and_sales_category_section_banner,
    _is_vision_total_row_name,
)

_BARCODE_HEADERS = [
    "Barcode",
    "Name",
    "Pack",
    "Opening",
    "Purchase",
    "Sale",
    "Closing",
    "Pur Value",
    "Sale Value",
    "Closing Value",
]


def _banner(name: str) -> dict:
    return {
        "product_name": name,
        "packing": None,
        "opening_qty": 0.0,
        "receipts_qty": 0.0,
        "sales_qty": 0.0,
        "closing_qty": 0.0,
        "sales_value": 0.0,
        "closing_value": 0.0,
        "extra": {
            "vision_column_headers": list(_BARCODE_HEADERS),
            "field_source": {
                "opening_qty": "printed",
                "sales_qty": "printed",
                "closing_qty": "printed",
            },
        },
    }


class TestStockAndSalesCategoryBanner(unittest.TestCase):
    def test_category_and_form_banners_dropped(self):
        for name in (
            "ANTIOXIDANTS",
            "BONES & JOINTS",
            "BRAIN",
            "CAPSULES",
            "CONSTIPATION",
            "CREAM",
            "DIABETES CARE",
            "DIGESTION",
            "EYE DROPS",
        ):
            with self.subTest(name=name):
                item = _banner(name)
                self.assertTrue(_is_stock_and_sales_category_section_banner(item), name)
                self.assertTrue(_is_non_product_vision_row(item), name)

    def test_total_value_category_is_total_not_sku(self):
        for name in (
            "Total Value (ANTIOXIDANTS)",
            "Total Value (-)",
            "Total Value (BRAIN)",
        ):
            with self.subTest(name=name):
                self.assertTrue(_is_vision_total_row_name(name), name)

    def test_real_sku_kept(self):
        item = {
            "product_name": "CONFIDO TAB",
            "packing": "60TAB",
            "product_code": "7758",
            "opening_qty": 57.0,
            "sales_qty": 38.0,
            "closing_qty": 119.0,
            "sales_value": 5800.70,
            "extra": {"vision_column_headers": list(_BARCODE_HEADERS)},
        }
        self.assertFalse(_is_stock_and_sales_category_section_banner(item))
        self.assertFalse(_is_non_product_vision_row(item))

    def test_total_care_sku_not_treated_as_banner(self):
        item = _banner("TOTAL CARE")
        self.assertFalse(_is_stock_and_sales_category_section_banner(item))

    def test_peel_drops_banners_and_total_value(self):
        result = {
            "source_file": "41.jpg",
            "line_items": [
                {
                    "product_name": "HIMA AMALAKI TAB",
                    "packing": "60TAB",
                    "opening_qty": 0.0,
                    "sales_qty": 23.0,
                    "closing_qty": 0.0,
                    "sales_value": 4567.11,
                    "extra": {"vision_column_headers": list(_BARCODE_HEADERS)},
                },
                _banner("ANTIOXIDANTS"),
                {
                    "product_name": "Total Value (ANTIOXIDANTS)",
                    "sales_qty": 23.0,
                    "sales_value": 4567.11,
                    "closing_value": 0.0,
                    "extra": {},
                },
                _banner("EYE DROPS"),
            ],
            "totals": {"sales_value": None, "closing_value": None, "extra": {}},
        }
        out = _peel_named_total_products(result)
        names = [i["product_name"] for i in out["line_items"]]
        self.assertEqual(names, ["HIMA AMALAKI TAB"])
        self.assertAlmostEqual(out["totals"]["sales_value"], 4567.11, places=2)

    def test_repair_sale_value_from_physical_cells(self):
        item = {
            "product_name": "CONFIDO TAB",
            "opening_qty": 57.0,
            "receipts_qty": 100.0,
            "sales_qty": 38.0,
            "sales_value": None,
            "closing_value": None,
            "extra": {
                "vision_column_headers": list(_BARCODE_HEADERS),
                "physical_cells": {
                    "0": "7758",
                    "1": "CONFIDO TAB",
                    "2": "60TAB",
                    "3": "57",
                    "4": "100",
                    "5": "38",
                    "6": "119",
                    "7": "0.00",
                    "8": "5800.70",
                    "9": "20123.18",
                },
                "field_source": {},
            },
        }
        self.assertTrue(_repair_barcode_sale_value_from_physical_cells(item))
        self.assertAlmostEqual(item["sales_value"], 5800.70, places=2)
        self.assertAlmostEqual(item["closing_value"], 20123.18, places=2)

    def test_repair_closing_value_left_shifted_into_sale_value(self):
        # Blank Pur Value: SaleVal→PurVal, CloseVal→SaleVal (ASHWAGANDHA-style).
        item = {
            "product_name": "HIMA ASHWAGANDHA TAB",
            "opening_qty": 60.0,
            "receipts_qty": 0.0,
            "sales_qty": 6.0,
            "closing_qty": 0.0,
            "purchase_value": 9531.54,
            "sales_value": 1059.06,
            "closing_value": None,
            "extra": {
                "vision_column_headers": list(_BARCODE_HEADERS),
                "physical_cells": {
                    "0": "412",
                    "1": "HIMA ASHWAGANDHA TAB",
                    "2": "60TAB",
                    "3": "60",
                    "4": "0",
                    "5": "6",
                    "6": "0.00",
                    "7": "9531.54",
                    "8": "1059.06",
                    "9": None,
                },
                "field_source": {},
            },
        }
        self.assertTrue(_repair_barcode_sale_value_from_physical_cells(item))
        self.assertAlmostEqual(item["sales_value"], 1059.06, places=2)
        self.assertIsNone(item["closing_value"])
        self.assertAlmostEqual(item["purchase_value"], 9531.54, places=2)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "barcode_pur_sale_close_value_shift"
        )
        self.assertAlmostEqual(cand["fields"]["sales_value"], 9531.54, places=2)
        self.assertAlmostEqual(cand["fields"]["closing_value"], 1059.06, places=2)

    def test_repair_zero_sale_closing_value_in_sales_value(self):
        item = {
            "product_name": "HIMA NEEM TAB",
            "opening_qty": 11.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "closing_qty": 11.0,
            "sales_value": 2038.64,
            "closing_value": None,
            "extra": {
                "vision_column_headers": list(_BARCODE_HEADERS),
                "physical_cells": {
                    "0": "1",
                    "3": "11",
                    "4": "0",
                    "5": "0",
                    "6": "11",
                    "7": "0.00",
                    "8": "2038.64",
                    "9": None,
                },
                "field_source": {},
            },
        }
        self.assertTrue(_repair_barcode_sale_value_from_physical_cells(item))
        self.assertAlmostEqual(item["sales_value"], 2038.64, places=2)
        self.assertIsNone(item["closing_value"])
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "barcode_zero_sale_closing_in_sales_value"
        )
        self.assertAlmostEqual(cand["fields"]["closing_value"], 2038.64, places=2)

    def test_repair_closing_money_parked_in_closing_qty(self):
        # Sale qty is closing; Closing cell holds Closing Value (AYURSLIM-style).
        item = {
            "product_name": "HIMA AYURSLIM CAP",
            "opening_qty": 0.0,
            "receipts_qty": 24.0,
            "sales_qty": 24.0,
            "closing_qty": None,
            "sales_value": 4921.84,
            "closing_value": 4921.84,
            "extra": {
                "vision_column_headers": list(_BARCODE_HEADERS),
                "physical_cells": {
                    "0": "5118",
                    "3": "0",
                    "4": "24",
                    "5": "24",
                    "6": "4921.84",
                    "7": "0.00",
                    "8": "4921.84",
                    "9": None,
                },
                "field_source": {},
            },
        }
        self.assertTrue(_repair_barcode_sale_value_from_physical_cells(item))
        self.assertEqual(item["sales_qty"], 24.0)
        self.assertIsNone(item["closing_qty"])
        self.assertAlmostEqual(item["sales_value"], 4921.84, places=2)
        self.assertAlmostEqual(item["closing_value"], 4921.84, places=2)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "barcode_close_money_in_qty"
        )
        self.assertEqual(cand["fields"]["closing_qty"], 24.0)
        self.assertEqual(cand["fields"]["sales_qty"], 0.0)


if __name__ == "__main__":
    unittest.main()

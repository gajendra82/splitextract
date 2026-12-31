"""Product wise stock statement photos whose Issues header OCRs as Tssues.

The geometry reader already keeps printed qty and the footer sales / closing
stock values. It must run before the vision table when the only miss is that
OCR token.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _is_product_wise_stock_statement_photo_text,
    extract_sales_statement,
)

PHOTO = Path(__file__).resolve().parents[1] / "1001191027.jpg"

PEEK = """
S.R.MEDICAL LINES, PARLAKHEMUNDI
Product wise stock statement from 01/10/2026 to 31/10/2026
Receipt Tssues Goods Stocks
Product Name Packing Opening Qty Free Qty Free sue Closing Sh.Exp Liqudation from Sale amount
"""


class TestProductWisePhotoIssuesOcr(unittest.TestCase):
    def test_tssues_header_is_the_product_wise_photo_layout(self):
        self.assertTrue(_is_product_wise_stock_statement_photo_text(PEEK))
        # A sheet that never prints Issues, even misread, stays out.
        self.assertFalse(
            _is_product_wise_stock_statement_photo_text(
                "Product wise stock statement\nOpening Receipt Closing Sh.Exp\n"
            )
        )

    @unittest.skipUnless(PHOTO.exists(), "uploaded product-wise photo missing")
    def test_uploaded_photo_keeps_printed_footer_and_rows(self):
        result = extract_sales_statement(PHOTO.read_bytes(), PHOTO.name)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "product_wise_stock_statement_image")
        self.assertEqual(result["totals"]["sales_value"], 8256.0)
        self.assertEqual(result["totals"]["closing_value"], 12319.0)
        by = {
            (i["product_name"], i.get("packing")): i
            for i in result.get("line_items") or []
        }
        bonn = by[("BONNISAN LIQUID", "200ML")]
        self.assertEqual(bonn["opening_qty"], 28.0)
        self.assertEqual(bonn["sales_qty"], 23.0)
        self.assertEqual(bonn["closing_qty"], 5.0)
        self.assertEqual(bonn["sales_value"], 2651.87)
        bresol = by[("BRESOL SYP", "200ML")]
        self.assertEqual(bresol["opening_qty"], 33.0)
        self.assertEqual(bresol["sales_qty"], 17.0)
        self.assertEqual(bresol["closing_qty"], 16.0)
        self.assertEqual(bresol["sales_value"], 2910.08)
        cystone = by[("CYSTONE SYRUP", "200ML")]
        self.assertEqual(cystone["opening_qty"], 22.0)
        self.assertEqual(cystone["closing_qty"], 22.0)
        self.assertEqual(cystone["sales_qty"], 0.0)
        self.assertEqual(cystone["sales_value"], 0.0)
        evecare = by[("EVECARE SYRAP", "200ML")]
        self.assertEqual(evecare["opening_qty"], 11.0)
        self.assertEqual(evecare["sales_qty"], 7.0)
        self.assertEqual(evecare["closing_qty"], 4.0)
        self.assertEqual(evecare["sales_value"], 1135.14)
        sept = by[("SEPTILIN SYRUP", "200ML")]
        self.assertEqual(sept["opening_qty"], 28.0)
        self.assertEqual(sept["sales_qty"], 9.0)
        self.assertEqual(sept["closing_qty"], 19.0)
        self.assertEqual(sept["sales_value"], 1558.71)


if __name__ == "__main__":
    unittest.main()

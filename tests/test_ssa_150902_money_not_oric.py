"""Regression tests for money-heavy STOCK & SALES ANALYSIS photos (150902.jpg).

Dot-matrix money-heavy OPENING/RECEIPT/ISSUE/CLOSING (+ DUMP/SCRAP) photos
whose OCR mangles header labels (e.g. ``ANALYSIg``, ``WAUINE``) must not
enter the qty-only ORIC reader and lose sales_value / closing_value / line money.
"""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from PIL import Image

from services.sales_statement_extractor import (
    _apply_ssa_qty_value_fields,
    _extract_ssa_oric_qty_only_photo,
    _is_ssa_oric_qty_only_text,
    _is_ssa_oric_qty_only_text_fuzzy,
    _parse_image,
    _peek_suggests_ssa_qty_value,
    _ssa_dump_phone_photo_candidate,
    _ssa_oric_text_has_money_decimals,
    empty_result,
)


RAMCO_MANGLED_PEEK = """
RAMCO PHARMA
GALI NO-2, IMLICHATTI, MUZAFFARPUR (BIHAR) 842001
Phone + 8969025928
HIMALAYA
STOCK & SALES ANALYSIg 01-09-2026 - 30-09-2026
TEM OESERIPTION ovens ecenrt stu come oe
BONNTSAN 100ML SY 1*100M 34 1566.92 - 0.00 - 0.00 34 1566.92
CONFIDO TAB 1*60 88 15165.62 - 0.00 15 2585.05 73 12580.57
CYSTONE FORTE TAB 1*30 28 2841.54 - 0.00 4 405.93 24 2435.61
CYSTONE SY 200ML 1*200ML 27 5189.19 - 0.00 6 1153.15 21 4036.03
CYSTONE TAB 1*60 18 3009.00 200 31841.22 16 2674.66 202 33767.61
"""


def _portrait_900x1600_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (900, 1600), (245, 245, 245)).save(buf, format="JPEG")
    return buf.getvalue()


class MoneyHeavySsaRoutingTests(unittest.TestCase):
    def test_money_heavy_mangled_analysis_claims_ssa_qty_value_and_blocks_oric(self):
        self.assertTrue(_ssa_oric_text_has_money_decimals(RAMCO_MANGLED_PEEK))
        self.assertFalse(_is_ssa_oric_qty_only_text(RAMCO_MANGLED_PEEK))
        self.assertFalse(_is_ssa_oric_qty_only_text_fuzzy(RAMCO_MANGLED_PEEK))
        self.assertTrue(_peek_suggests_ssa_qty_value(RAMCO_MANGLED_PEEK))
        img = _portrait_900x1600_jpeg()
        self.assertTrue(_ssa_dump_phone_photo_candidate(img, RAMCO_MANGLED_PEEK))

    def test_comma_thousands_not_miscounted_as_money_decimals(self):
        qty_with_commas = "STOCK & SALES ANALYSIS\n1,000 2,000 3,000 4,000 5,000 6,000"
        self.assertFalse(_ssa_oric_text_has_money_decimals(qty_with_commas))

    def test_oric_qty_only_photo_skips_when_variant_has_money_decimals(self):
        dot_loss_mid_band = (
            "STOCK & SALES ANALYSIS\n"
            "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
            "CONFIDO TAB 1*60 88 1516562 0 15 258505 73 1258057\n"
        )
        with patch(
            "services.sales_statement_extractor._ssa_oric_ocr_variant_texts",
            return_value=[("gray", RAMCO_MANGLED_PEEK), ("band_mid", dot_loss_mid_band)],
        ):
            self.assertIsNone(
                _extract_ssa_oric_qty_only_photo(
                    b"fake", "150902.jpg", ".jpg", ocr_hint=""
                )
            )

    def test_parse_image_routes_money_heavy_analysis_past_oric_to_ssa_dump(self):
        img = _portrait_900x1600_jpeg()
        fake_dump = empty_result("150902.jpg", "jpg")
        fake_dump["line_items"] = [
            {
                "product_name": "PLATENZA TAB",
                "packing": "1*30",
                "opening_qty": 45.0,
                "opening_value": 5026.34,
                "receipts_qty": 0.0,
                "sales_qty": 17.0,
                "sales_value": 1898.84,
                "closing_qty": 28.0,
                "closing_value": 3127.50,
                "extra": {"opening_value": 5026.34, "purchase_value": 0.0},
            }
        ]
        fake_dump["totals"] = {
            "sales_value": 51846.95,
            "closing_value": 201964.88,
            "extra": {
                "extraction_method": "ssa_qty_value_vision",
                "sales_qty": 326.0,
                "closing_qty": 1385.0,
            },
        }
        with patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value=RAMCO_MANGLED_PEEK,
        ), patch(
            "services.sales_statement_extractor._extract_ssa_oric_qty_only_photo",
            side_effect=AssertionError("qty-only ORIC must not run on money-heavy sheet"),
        ), patch(
            "services.sales_statement_extractor._extract_ssa_opening_receipt_issue_dump_image",
            return_value=fake_dump,
        ) as dump_mock:
            out = _parse_image(img, "150902.jpg", ".jpg")
        dump_mock.assert_called_once()
        self.assertEqual(
            out["totals"]["extra"]["extraction_method"], "ssa_qty_value_vision"
        )
        self.assertEqual(out["totals"]["sales_value"], 51846.95)

    def test_apply_ssa_qty_value_fields_peels_redundant_pack_suffix(self):
        parsed = {
            "stockist_name": "RAMCO PHARMA",
            "company_name": "HIMALAYA",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "KOFLET H LOZENGES GINGER FLAV 1*6",
                    "packing": "1*6",
                    "opening_qty": 156,
                    "opening_value": 3145.12,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 10,
                    "sales_value": 201.61,
                    "closing_qty": 146,
                    "closing_value": 2943.51,
                    "extra": {"dump_qty": 146},
                }
            ],
            "totals": {
                "sales_value": 51846.95,
                "closing_value": 201964.88,
                "extra": {"sales_qty": 326, "closing_qty": 1385},
            },
        }
        out = _apply_ssa_qty_value_fields(empty_result("150902.jpg", "jpg"), parsed)
        item = out["line_items"][0]
        self.assertEqual(item["product_name"], "KOFLET H LOZENGES GINGER FLAV")
        self.assertEqual(item["packing"], "1*6")
        self.assertEqual(item["sales_qty"], 10.0)
        self.assertEqual(item["sales_value"], 201.61)

    def test_apply_ssa_qty_value_fields_aliases_footer_purchase_value(self):
        from services.stock_reconciliation import apply_stock_reconciliation

        parsed = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "HIORA K TOOTH PASTE",
                    "packing": "1*100GM",
                    "opening_qty": 8,
                    "opening_value": 864.48,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 104,
                    "sales_value": 10990.50,
                    "closing_qty": 4,
                    "closing_value": 432.24,
                    "extra": {"dump_qty": 4},
                }
            ],
            "totals": {
                "sales_value": 10990.50,
                "closing_value": 432.24,
                "extra": {
                    "opening_qty": 8,
                    "opening_value": 864.48,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 104,
                    "closing_qty": 4,
                },
            },
        }
        out = _apply_ssa_qty_value_fields(empty_result("dbd.jpg", "jpg"), parsed)
        extra_t = out["totals"]["extra"]
        self.assertEqual(extra_t.get("receipts_value"), 10806.0)
        self.assertEqual(extra_t.get("purchase_value"), 10806.0)
        reconciled = apply_stock_reconciliation(out, request_id="dbd-test", page=1)
        fin = reconciled["totals"]["extra"]["financial_validation"]
        self.assertTrue(fin["printed_footer_complete"])
        self.assertTrue(fin["is_valid"])
        self.assertTrue(reconciled["totals"]["extra"]["source_reconciliation"]["is_valid"])


if __name__ == "__main__":
    unittest.main()

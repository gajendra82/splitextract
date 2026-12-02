"""PROMPT Datewise screenshots must not be stolen by SSA ORIC band chrome."""

from __future__ import annotations

import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _is_prompt_datewise_stock_statement,
    _is_ssa_oric_qty_only_text,
    _is_ssa_oric_qty_only_text_fuzzy,
    _parse_prompt_datewise_ocr_product_line,
    _parse_prompt_datewise_ocr_text,
    extract_sales_statement,
)


TOLLYJOY_OCR = """
TOLLYJOY PHARMA (GDM)
PLOT 206 SECTOR 1 A, OPP HERO SHOW ROOM
GANDHIDHAM-370201
Phone No. :02836221271
Stock Statement (Datewise) From: 01-09-2026 To: 30-09-2026
Product Name Pack ‘OpStk Pur Sales Cistk
Qty Qty Qty mount Qty Amount A3Mn E/E Age Exp
THE HIMALAYA DRUG CO ‘ZEAL THE HIMALATA DEUG CO
2 ABANA TAB 1*60TAB 1 30 1 168 30 4997 4 5 2
4 BLEMINOR ANTIBLEMI 1X30ML 32 -3 0 0 29 5034 3 69 -
6 CLARINA ANTI ACNE C 1X30GM 24 0 6 878 18 2334 4 3 -
9 CONFIDO TAB 60'S 1*60TAB 108 0 43 7961 65 10668 87 - -
52 TENTEX FORTE TAB 10 1*10TAB 198 298 74 7816 422 39882 92 - -
57 YASHTIMADHU CAP 1X60 8 8 0 0 0 0 0 - -
Total: 1956 1574 801 116204 2729 359021 AppExp: 1096 L/Sale
Bills: 26/SZ-094087 (Rs.77,500)
For, TOLLYJOY PHARMA (GDM)
"""

ORIC_CHROME_ON_DATEWISE = (
    "STOCK & SALES ANALYSIS\n"
    "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
    + TOLLYJOY_OCR
)

SCREENSHOT = Path(
    r"C:\Users\gajen\Downloads\Screenshot_20261026_212158_WPS Office.jpg"
)


class TestDatewiseOcrGates(unittest.TestCase):
    def test_ocr_clstk_variants_are_datewise(self):
        self.assertTrue(_is_prompt_datewise_stock_statement(TOLLYJOY_OCR))
        self.assertFalse(_is_ssa_oric_qty_only_text(TOLLYJOY_OCR))
        self.assertFalse(_is_ssa_oric_qty_only_text_fuzzy(TOLLYJOY_OCR))

    def test_synthetic_oric_chrome_does_not_claim_datewise_body(self):
        self.assertTrue(_is_prompt_datewise_stock_statement(ORIC_CHROME_ON_DATEWISE))
        self.assertFalse(_is_ssa_oric_qty_only_text(ORIC_CHROME_ON_DATEWISE))
        self.assertFalse(_is_ssa_oric_qty_only_text_fuzzy(ORIC_CHROME_ON_DATEWISE))


class TestDatewiseOcrParse(unittest.TestCase):
    def test_product_line_mapping(self):
        abana = _parse_prompt_datewise_ocr_product_line(
            "2 ABANA TAB 1*60TAB 1 30 1 168 30 4997 4 5 2"
        )
        self.assertIsNotNone(abana)
        self.assertEqual(abana["product_name"], "ABANA TAB")
        self.assertEqual(abana["packing"], "1*60TAB")
        self.assertEqual(abana["opening_qty"], 1.0)
        self.assertEqual(abana["receipts_qty"], 30.0)
        self.assertEqual(abana["sales_qty"], 1.0)
        self.assertEqual(abana["sales_value"], 168.0)
        self.assertEqual(abana["closing_qty"], 30.0)
        self.assertEqual(abana["closing_value"], 4997.0)

    def test_digit_letter_garbage_does_not_shift_columns(self):
        # "4B" must not become sales_qty=4 with Amount shifted left.
        self.assertIsNone(
            _parse_prompt_datewise_ocr_product_line(
                "9 CONFIDO TAB 60'S 1*60TAB 108 0 4B 7961 65 10668 87 - -"
            )
        )

    def test_negative_pur_qty_preserved(self):
        row = _parse_prompt_datewise_ocr_product_line(
            "4 BLEMINOR ANTIBLEMI 1X30ML 32 -3 0 0 29 5034 3 69 -"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["opening_qty"], 32.0)
        self.assertEqual(row["receipts_qty"], -3.0)
        self.assertEqual(row["sales_qty"], 0.0)
        self.assertEqual(row["closing_qty"], 29.0)
        self.assertEqual(row["closing_value"], 5034.0)

    def test_emdash_glued_pack_keeps_signed_pur(self):
        # Upscaled OCR: "—1X30ML" before a printed negative Pur Qty.
        row = _parse_prompt_datewise_ocr_product_line(
            "4 BLEMINOR ANTIBLEMI —1X30ML 32 -3 0 0 29 5034 3 69 :"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["packing"], "1X30ML")
        self.assertEqual(row["receipts_qty"], -3.0)

    def test_split_minus_token_joins_to_signed_pur(self):
        row = _parse_prompt_datewise_ocr_product_line(
            "4 BLEMINOR ANTIBLEMI 1X30ML 32 - 3 0 0 29 5034 3 69 -"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["receipts_qty"], -3.0)

    def test_ocr_dropped_pur_minus_restored_by_identity(self):
        # Both OCR passes may lose the minus; Op-|Pur|=Cl with Sales=0.
        yas = _parse_prompt_datewise_ocr_product_line(
            "57 YASHTIMADHU CAP 1X60 8 8 0 0 0 0 0 - -"
        )
        self.assertIsNotNone(yas)
        self.assertEqual(yas["receipts_qty"], -8.0)
        self.assertEqual(yas["closing_qty"], 0.0)
        self.assertEqual(
            (yas.get("extra") or {}).get("field_source", {}).get("receipts_qty"),
            "ocr_sign_restored",
        )
        # Unsigned BLEMINOR also restores when identity uniquely needs minus.
        ble = _parse_prompt_datewise_ocr_product_line(
            "4 BLEMINOR ANTIBLEMI 1X30ML 32 3 0 0 29 5034 3 69 -"
        )
        self.assertIsNotNone(ble)
        self.assertEqual(ble["receipts_qty"], -3.0)

    def test_balanced_positive_pur_not_flipped(self):
        abana = _parse_prompt_datewise_ocr_product_line(
            "2 ABANA TAB 1*60TAB 1 30 1 168 30 4997 4 5 2"
        )
        self.assertIsNotNone(abana)
        self.assertEqual(abana["receipts_qty"], 30.0)

    def test_full_ocr_text(self):
        result = _parse_prompt_datewise_ocr_text(TOLLYJOY_OCR, "tollyjoy.jpg")
        self.assertIsNotNone(result)
        self.assertEqual(result["stockist_name"], "TOLLYJOY PHARMA (GDM)")
        self.assertEqual(result["period_from"], "2026-09-01")
        self.assertEqual(result["period_to"], "2026-09-30")
        self.assertEqual(result["totals"]["extra"]["extraction_method"], "prompt_datewise_ocr")
        self.assertEqual(result["totals"]["sales_value"], 116204.0)
        self.assertEqual(result["totals"]["closing_value"], 359021.0)
        by_name = {i["product_name"]: i for i in result["line_items"]}
        bleminor = by_name["BLEMINOR ANTIBLEMI"]
        self.assertEqual(bleminor["opening_qty"], 32.0)
        self.assertEqual(bleminor["receipts_qty"], -3.0)
        self.assertEqual(bleminor["closing_qty"], 29.0)
        yas = by_name["YASHTIMADHU CAP"]
        self.assertEqual(yas["opening_qty"], 8.0)
        self.assertEqual(yas["receipts_qty"], -8.0)
        self.assertEqual(yas["closing_qty"], 0.0)
        confido = by_name["CONFIDO TAB 60'S"]
        self.assertEqual(confido["opening_qty"], 108.0)
        self.assertEqual(confido["sales_qty"], 43.0)
        self.assertEqual(confido["sales_value"], 7961.0)
        self.assertEqual(confido["closing_qty"], 65.0)
        self.assertEqual(confido["closing_value"], 10668.0)
        tentex = by_name["TENTEX FORTE TAB 10"]
        self.assertEqual(tentex["opening_qty"], 198.0)
        self.assertEqual(tentex["receipts_qty"], 298.0)
        self.assertEqual(tentex["sales_qty"], 74.0)
        self.assertEqual(tentex["closing_qty"], 422.0)
        self.assertEqual(tentex["closing_value"], 39882.0)


@unittest.skipUnless(SCREENSHOT.is_file(), "missing Datewise screenshot fixture")
class TestDatewiseScreenshotLive(unittest.TestCase):
    def test_screenshot_uses_datewise_not_oric(self):
        result = extract_sales_statement(
            SCREENSHOT.read_bytes(), SCREENSHOT.name
        )
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "prompt_datewise_ocr")
        self.assertEqual(result.get("stockist_name"), "TOLLYJOY PHARMA (GDM)")
        self.assertGreaterEqual(len(result.get("line_items") or []), 20)
        by_name = {
            str(i.get("product_name") or ""): i for i in result["line_items"]
        }
        abana = next(v for k, v in by_name.items() if "ABANA" in k)
        self.assertEqual(abana["opening_qty"], 1.0)
        self.assertEqual(abana["receipts_qty"], 30.0)
        self.assertEqual(abana["sales_qty"], 1.0)
        self.assertEqual(abana["sales_value"], 168.0)
        self.assertEqual(abana["closing_qty"], 30.0)
        self.assertEqual(abana["closing_value"], 4997.0)
        self.assertNotEqual(abana["opening_qty"], 4997.0)
        bleminor = next(v for k, v in by_name.items() if "BLEMINOR" in k)
        self.assertEqual(bleminor["opening_qty"], 32.0)
        self.assertEqual(bleminor["receipts_qty"], -3.0)
        self.assertEqual(bleminor["closing_qty"], 29.0)
        self.assertEqual(bleminor["closing_value"], 5034.0)
        yas = next(v for k, v in by_name.items() if "YASHTIMADHU" in k)
        self.assertEqual(yas["opening_qty"], 8.0)
        self.assertEqual(yas["receipts_qty"], -8.0)
        self.assertEqual(yas["closing_qty"], 0.0)
        # Closing Amount must not land in opening_qty (the old ORIC failure).
        for item in result["line_items"]:
            self.assertLess(
                float(item.get("opening_qty") or 0),
                5000,
                item.get("product_name"),
            )
        self.assertEqual(result["totals"].get("sales_value"), 116204.0)
        self.assertEqual(result["totals"].get("closing_value"), 359021.0)


if __name__ == "__main__":
    unittest.main()

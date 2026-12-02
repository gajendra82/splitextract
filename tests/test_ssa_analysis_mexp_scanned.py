"""STOCK & SALES ANALYSIS OPENING|RECEIPT|ISSUE|CLOSING|M.EXP scanned photos.

ISSUE is sales_qty; product sales_value stays null; printed TOTAL ISSUE is money.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _is_marg_closing_mexp_photo_text,
    _marg_mexp_prepare_vision_jpeg,
    _normalize_marg_mexp_vision_items,
    _ssa_oric_item_balances,
    _ssa_oric_repair_row_qtys,
)


class SsaAnalysisMexpChromeTests(unittest.TestCase):
    def test_mexp_header_detects(self):
        text = (
            "STOCK & SALES ANALYSIS\n"
            "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING M.EXP\n"
            "ABANA TABLETS 60'S 64 - 8 56 2/27\n"
        )
        self.assertTrue(_is_marg_closing_mexp_photo_text(text))

    def test_normalize_maps_issue_to_sales_qty(self):
        items = _normalize_marg_mexp_vision_items(
            [
                {
                    "product_name": "BONNISAN DROPS",
                    "packing": "30ML",
                    "opening_qty": 105,
                    "receipts_qty": 0,
                    "sales_qty": 70,
                    "closing_qty": 35,
                    "extra": {"m_exp": "9/27"},
                }
            ]
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sales_qty"], 70.0)
        self.assertEqual(items[0]["opening_qty"], 105.0)
        self.assertEqual(items[0]["closing_qty"], 35.0)
        self.assertIsNone(items[0].get("sales_value"))

    def test_prepare_vision_jpeg_table_crops(self):
        from PIL import Image
        import io

        im = Image.new("RGB", (1200, 1800), "white")
        raw = io.BytesIO()
        im.save(raw, format="PNG")
        out = _marg_mexp_prepare_vision_jpeg(raw.getvalue())
        cropped = Image.open(io.BytesIO(out))
        self.assertEqual(cropped.format, "JPEG")
        self.assertLessEqual(max(cropped.size), 2400)
        self.assertGreaterEqual(min(cropped.size), 900)

    def test_closing_sign_flip_repairs_dropped_minus(self):
        item = {
            "product_name": "SEPTILIN SYRUP",
            "opening_qty": 74.0,
            "receipts_qty": 28.0,
            "sales_qty": 125.0,
            "closing_qty": 23.0,
            "extra": {"field_source": {}},
        }
        _ssa_oric_repair_row_qtys(item)
        self.assertEqual(item["closing_qty"], -23.0)
        self.assertTrue(_ssa_oric_item_balances(item))
        self.assertEqual(
            item["extra"]["field_source"]["closing_qty"], "oric_closing_sign_flip"
        )


class SsaAnalysisMexpScannedLiveTests(unittest.TestCase):
    @unittest.skipUnless(
        os.path.isfile(r"C:\Users\adity\Downloads\IMG_9262.pdf")
        and os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower()
        in {"1", "true", "yes", "on"},
        "live IMG_9262.pdf + STOCK_TEST_ALLOW_LIVE_GEMINI=1 required",
    )
    def test_live_img9262_optional(self):
        from services.stock_direct_vision import extract_ssa_analysis_mexp_scanned_pdf

        path = Path(r"C:\Users\adity\Downloads\IMG_9262.pdf")
        result = extract_ssa_analysis_mexp_scanned_pdf(path.read_bytes(), path.name)
        self.assertIsNotNone(result)
        assert result is not None
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertGreaterEqual(len(result.get("line_items") or []), 20)
        self.assertEqual(extra.get("extraction_method"), "marg_closing_mexp_photo")
        self.assertTrue(extra.get("qty_only"))

        drops = next(
            (
                it
                for it in result["line_items"]
                if "BONNISAN" in (it.get("product_name") or "").upper()
                and "DROP" in (it.get("product_name") or "").upper()
            ),
            None,
        )
        self.assertIsNotNone(drops)
        assert drops is not None
        self.assertEqual(drops["sales_qty"], 70.0)
        self.assertEqual(drops["opening_qty"], 105.0)
        self.assertEqual(drops["closing_qty"], 35.0)
        self.assertIsNone(drops.get("sales_value"))

        sept = next(
            (
                it
                for it in result["line_items"]
                if "SEPTILIN" in (it.get("product_name") or "").upper()
                and abs(float(it.get("sales_qty") or 0) - 125.0) < 0.51
            ),
            None,
        )
        self.assertIsNotNone(sept)
        assert sept is not None
        self.assertEqual(sept["opening_qty"], 74.0)
        self.assertEqual(sept["receipts_qty"], 28.0)
        self.assertEqual(sept["sales_qty"], 125.0)

        sv = result["totals"].get("sales_value")
        self.assertIsNotNone(sv)
        self.assertGreaterEqual(float(sv), 700000.0)
        self.assertLessEqual(float(sv), 800000.0)


if __name__ == "__main__":
    unittest.main()

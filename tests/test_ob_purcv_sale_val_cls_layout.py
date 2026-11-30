"""STOCK AND SALES STATEMENT: OB|PURC|PURCV|sale|Sale Val|CLS|CLS Val.

LstSL Open/Recd Vision must not claim this family (it forces line
sales_value=0 and parks the STOCK footer as totals.sales_value).
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.stock_direct_vision import (
    STOCK_SALES_OP_QTY_VAL_VISION_PROMPT,
    _has_stock_sales_op_qty_val_headers,
    _text_looks_like_ob_purcv_sale_val_cls_chrome,
)
from services.stock_header_resolver import normalize_header
from services.stock_native_tables import resolver_ready


FIXTURE = Path(
    r"C:\Users\adity\Downloads\ff76a00d-98ad-46b7-8614-07330f2d1f6e5153806328686247252.jpg"
)

_LIVE = os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

CHROME = (
    "RAVIDHAN ENTERPRISES\n"
    "STOCK AND SALES STATEMENT\n"
    "From Month: OCT 2026 Upto Month: OCT 2026\n"
    "PCode Product Name Packing OB PURC PURCV sale Sale Val CLS CLS Val MRP\n"
    "ASHVAGANDHA TAB 60 TAB 15 60 11953.80 43 8519.30 32 6350.00 247.00\n"
)


class TestObPurcvSaleValClsChrome(unittest.TestCase):
    def test_detects_layout_from_headers(self):
        self.assertTrue(_text_looks_like_ob_purcv_sale_val_cls_chrome(CHROME))
        self.assertTrue(_has_stock_sales_op_qty_val_headers(CHROME))

    def test_does_not_claim_medica_or_lstsl(self):
        medica = "STOCK STATEMENT\nOPSTK PURCH SALE SALE VAL IN/OT STOCK STK VAL\n"
        lstsl = (
            "Stock & Sales Report\n"
            "Product Pack LstSL Open Recd Sales Close Order Pend Stk.Value\n"
        )
        self.assertFalse(_text_looks_like_ob_purcv_sale_val_cls_chrome(medica))
        self.assertFalse(_text_looks_like_ob_purcv_sale_val_cls_chrome(lstsl))
        self.assertFalse(_has_stock_sales_op_qty_val_headers(medica))

    def test_sale_val_and_cls_val_resolve(self):
        self.assertEqual(normalize_header("Sale Val"), "sale val")
        self.assertEqual(normalize_header("CLS Val"), "cls val")
        cells = [
            {"text": t, "col_index": i, "x_center": 10.0 + i * 15}
            for i, t in enumerate(
                [
                    "Product Name",
                    "Packing",
                    "OB",
                    "PURC",
                    "PURCV",
                    "sale",
                    "Sale Val",
                    "CLS",
                    "CLS Val",
                    "MRP",
                ]
            )
        ]
        ready = resolver_ready(cells)
        self.assertTrue(ready.get("resolved"))
        by_text = {
            str(c.get("header_text") or ""): str(c.get("canonical") or "")
            for c in (ready.get("columns") or [])
        }
        self.assertEqual(by_text.get("Sale Val"), "sales_value")
        self.assertEqual(by_text.get("CLS Val"), "closing_value")
        self.assertEqual(by_text.get("sale"), "sales_qty")
        self.assertEqual(by_text.get("OB"), "opening_qty")

    def test_prompt_maps_sale_val_aliases(self):
        prompt = STOCK_SALES_OP_QTY_VAL_VISION_PROMPT
        self.assertIn("Sale Val", prompt)
        self.assertIn("CLS Val", prompt)
        self.assertIn("OB", prompt)


@unittest.skipUnless(
    _LIVE and FIXTURE.is_file(),
    "needs STOCK_TEST_ALLOW_LIVE_GEMINI=1 and OB|Sale Val photo fixture",
)
class TestObPurcvSaleValClsLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from services.sales_statement_extractor import extract_sales_statement

        cls.result = extract_sales_statement(FIXTURE.read_bytes(), FIXTURE.name)
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in cls.result.get("line_items") or []
        }

    def test_uses_sale_val_vision_not_lstsl(self):
        method = str(self.extra.get("extraction_method") or "")
        self.assertNotEqual(method, "lstsl_open_recd_vision")
        self.assertNotIn("lstsl", method)
        self.assertTrue(
            "stock_sales_op_qty_val" in method
            or "op_qty_val" in method
            or "vision" in method,
            method,
        )

    def test_printed_sale_val_on_rows(self):
        ash = None
        for key, item in self.by_name.items():
            if "ASHVAGANDHA" in key or "ASHWAGANDHA" in key:
                ash = item
                break
        self.assertIsNotNone(ash)
        self.assertEqual(ash.get("sales_qty"), 43.0)
        # Printed Sale Val 8519.30 — allow small OCR drift.
        self.assertGreaterEqual(float(ash.get("sales_value") or 0), 8500.0)
        self.assertLessEqual(float(ash.get("sales_value") or 0), 8530.0)

        brahmi = None
        for key, item in self.by_name.items():
            if "BRAHMI" in key:
                brahmi = item
                break
        self.assertIsNotNone(brahmi)
        self.assertEqual(brahmi.get("sales_qty"), 5.0)
        self.assertAlmostEqual(float(brahmi.get("sales_value") or 0), 990.5, places=1)

        n_sv = sum(
            1
            for item in (self.result.get("line_items") or [])
            if abs(float(item.get("sales_value") or 0)) > 0.05
        )
        self.assertGreaterEqual(n_sv, 5)


if __name__ == "__main__":
    unittest.main()

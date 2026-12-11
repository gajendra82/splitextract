"""Sideways Marg OPENING|RECEIPT|ISSUE|CLOSING → ORIC qty-only, not dump."""

from __future__ import annotations

import os
import unittest

from services.sales_statement_extractor import (
    _ssa_dump_result_looks_qty_only_product_rows,
    _ssa_oric_qty_only_portrait_noise_enabled,
)


class SsaOricPortraitNoiseRouteTests(unittest.TestCase):
    def test_portrait_noise_oric_toggle_default_on(self):
        prev = os.environ.pop("STOCK_SSA_ORIC_PORTRAIT_NOISE", None)
        try:
            self.assertTrue(_ssa_oric_qty_only_portrait_noise_enabled())
        finally:
            if prev is None:
                os.environ.pop("STOCK_SSA_ORIC_PORTRAIT_NOISE", None)
            else:
                os.environ["STOCK_SSA_ORIC_PORTRAIT_NOISE"] = prev

    def test_dump_qty_only_product_rows_detector(self):
        dump = {
            "line_items": [
                {
                    "product_name": "GUDUCHI TAB",
                    "opening_qty": 0.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                    "sales_value": 0.0,
                    "closing_value": 0.0,
                },
                {
                    "product_name": "HIMCOSID SYP *",
                    "opening_qty": 56.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 33.0,
                    "closing_qty": 23.0,
                    "sales_value": 0.0,
                    "closing_value": 0.0,
                },
                {
                    "product_name": "KOFLET JAR",
                    "opening_qty": 0.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                    "sales_value": 0.0,
                    "closing_value": 0.0,
                },
                {
                    "product_name": "KOFLET SYP *",
                    "opening_qty": 56.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 31.0,
                    "closing_qty": 25.0,
                    "sales_value": 0.0,
                    "closing_value": 0.0,
                },
                {
                    "product_name": "RUMALAYA FORTE",
                    "opening_qty": 67.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 32.0,
                    "closing_qty": 35.0,
                    "sales_value": 0.0,
                    "closing_value": 0.0,
                },
            ]
        }
        self.assertTrue(_ssa_dump_result_looks_qty_only_product_rows(dump))
        dump["line_items"][1]["sales_value"] = 1200.0
        self.assertFalse(_ssa_dump_result_looks_qty_only_product_rows(dump))


_LIVE_JPG = (
    r"C:\Users\adity\Downloads\3d61f315-0bcf-485b-8462-95e553963edf6697153592965304881"
    r"_20261102164217_5jLAQkw2.jpg"
)
_LIVE_GEMINI = os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


@unittest.skipUnless(
    _LIVE_GEMINI and os.path.isfile(_LIVE_JPG),
    "needs STOCK_TEST_ALLOW_LIVE_GEMINI=1 and Marg phone JPG fixture",
)
class SsaOricPortraitNoiseLiveTests(unittest.TestCase):
    def test_live_himcosid_keeps_guduchi_zero(self):
        from services.sales_statement_extractor import extract_sales_statement

        with open(_LIVE_JPG, "rb") as fh:
            result = extract_sales_statement(fh.read(), "marg_oric.jpg")
        items = {
            str(it.get("product_name") or "").upper(): it
            for it in (result.get("line_items") or [])
            if isinstance(it, dict)
        }
        gud = items.get("GUDUCHI TAB") or {}
        him = items.get("HIMCOSID SYP *") or {}
        self.assertEqual(float(gud.get("opening_qty") or 0), 0.0)
        self.assertEqual(float(him.get("opening_qty") or 0), 56.0)
        self.assertEqual(float(him.get("sales_qty") or 0), 33.0)
        self.assertEqual(float(him.get("closing_qty") or 0), 23.0)
        totals = result.get("totals") or {}
        self.assertEqual(float(totals.get("sales_value") or 0), 55788.0)
        extra = totals.get("extra") or {}
        self.assertEqual(
            extra.get("early_vision_reason"),
            "ssa_oric_qty_only_portrait_noise",
        )


if __name__ == "__main__":
    unittest.main()

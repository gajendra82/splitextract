"""PharmAssist Sep|Aug must not become Op/Pur; Sale must not park under Pur."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _ssa_dump_result_looks_like_pharmassist_sep_aug_shift,
)
from services.stock_direct_vision import (
    _pharmassist_money_looks_like_footer,
    _pharmassist_repair_sale_parked_in_pur,
    _pharmassist_row_balances,
)


_D839_JPG = Path(
    r"C:\Users\adity\Downloads\d839669d-5b57-4f69-9b90-55caa934bfb73211641483822365431.jpg"
)


class PharmAssistSaleSlotTests(unittest.TestCase):
    def test_sale_unpark_from_pur(self):
        item = {
            "product_name": "RUMALAYA GEL",
            "opening_qty": 54.0,
            "receipts_qty": 5.0,
            "sales_qty": 0.0,
            "closing_qty": 49.0,
            "sales_value": 500.0,
            "closing_value": 4900.0,
            "extra": {},
        }
        self.assertTrue(_pharmassist_repair_sale_parked_in_pur(item))
        self.assertEqual(item["sales_qty"], 5.0)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertTrue(_pharmassist_row_balances(item))

    def test_ssa_dump_sep_aug_shift_detector(self):
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "RUMALAYA GEL",
                    "opening_qty": 1.0,
                    "receipts_qty": 17.0,
                    "sales_qty": 54.0,
                    "closing_qty": 0.0,
                    "sales_value": None,
                },
                {"product_name": "ZERO A", "opening_qty": 0, "sales_qty": 0},
                {"product_name": "ZERO B", "opening_qty": 0, "sales_qty": 0},
            ],
        }
        self.assertTrue(_ssa_dump_result_looks_like_pharmassist_sep_aug_shift(result))

    def test_footer_accepts_small_whole_rupee_sales(self):
        # Sparse PharmAssist sheets print Sales 500.00 / Closing 4900.00.
        self.assertTrue(
            _pharmassist_money_looks_like_footer(500.0, 5400.0, loose_sales=True)
        )
        self.assertTrue(_pharmassist_money_looks_like_footer(4900.0, 5400.0))
        self.assertFalse(
            _pharmassist_money_looks_like_footer(50.0, 5400.0, loose_sales=False)
        )


class PharmAssistTrustLiveTests(unittest.TestCase):
    @unittest.skipUnless(
        _D839_JPG.is_file()
        and os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower()
        in {"1", "true", "yes", "on"},
        "live d839 Trust PharmAssist jpg + STOCK_TEST_ALLOW_LIVE_GEMINI=1",
    )
    def test_live_d839_rumalaya_gel(self):
        from services.sales_statement_extractor import extract_sales_statement

        result = extract_sales_statement(_D839_JPG.read_bytes(), _D839_JPG.name)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("layout"), "pharmassist_stock_sale")
        gel = next(
            (
                it
                for it in result.get("line_items") or []
                if "RUMALAYA" in (it.get("product_name") or "").upper()
                and "GEL" in (it.get("product_name") or "").upper()
            ),
            None,
        )
        self.assertIsNotNone(gel)
        assert gel is not None
        self.assertEqual(gel["opening_qty"], 54.0)
        self.assertEqual(gel["sales_qty"], 5.0)
        self.assertEqual(gel["closing_qty"], 49.0)
        self.assertEqual(float(gel["sales_value"]), 500.0)
        self.assertEqual(float(gel["closing_value"]), 4900.0)
        self.assertEqual(float(result["totals"]["sales_value"]), 500.0)
        self.assertEqual(float(result["totals"]["closing_value"]), 4900.0)


if __name__ == "__main__":
    unittest.main()

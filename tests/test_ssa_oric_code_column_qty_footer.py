"""CODE|ITEM|OPENING|RECEIPT|ISSUE|CLOSING qty-only ORIC layout family.

Peel printed CODE into product_code (numeric + A00558-style). When the
TOTAL footer disagrees with product-line qty sums and no VALUE column is
printed, keep printed totals, flag TOTAL_MISMATCH, and never remap ISSUE /
CLOSING digits into sales_value / closing_value. Quality/recon must not
claim success when that footer gap remains unresolved.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.extraction_quality import evaluate_extraction_quality
from services.sales_statement_extractor import _parse_ps_pharma_statement
from services.stock_native_resolver import (
    apply_universal_sales_qty_value_fallback,
    fields_to_line_item,
)
from services.stock_reconciliation import apply_stock_reconciliation


KV_ORIC_CODE = """
K V PHARMA
STOCK & SALES ANALYSIS 01-10-2026 - 31-10-2026
CODE ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING
HIMALAYA ZANDRA
00016 ABANA 60'S 0 0 0 0
10467 AMALAKI TAB 60'S 12 0 4 8
A00558 HADJOD TAB 60'S 5 10 7 8
A00559 SHALLAKI TAB 60'S 0 20 15 5
A00572 THIRIPALA CHOO TAB 60'S 3 0 1 2
TOTAL 39247 371454 428704 28205
"""


class TestSsaOricCodeColumnPeel(unittest.TestCase):
    def test_numeric_and_alpha_codes_split_from_name(self):
        result = _parse_ps_pharma_statement(KV_ORIC_CODE, "kv_oric.pdf")
        self.assertIsNotNone(result)
        by_code = {i["product_code"]: i for i in result["line_items"]}
        self.assertEqual(by_code["00016"]["product_name"], "ABANA")
        self.assertEqual(by_code["10467"]["product_name"], "AMALAKI TAB")
        self.assertEqual(by_code["A00558"]["product_name"], "HADJOD TAB")
        self.assertEqual(by_code["A00559"]["product_name"], "SHALLAKI TAB")
        self.assertEqual(by_code["A00572"]["product_name"], "THIRIPALA CHOO TAB")
        self.assertEqual(by_code["10467"]["opening_qty"], 12.0)
        self.assertEqual(by_code["10467"]["sales_qty"], 4.0)
        self.assertEqual(by_code["10467"]["closing_qty"], 8.0)
        self.assertEqual(by_code["A00558"]["opening_qty"], 5.0)
        self.assertEqual(by_code["A00558"]["receipts_qty"], 10.0)
        self.assertEqual(by_code["A00558"]["sales_qty"], 7.0)
        self.assertEqual(by_code["A00558"]["closing_qty"], 8.0)
        for item in result["line_items"]:
            self.assertIsNone(item.get("sales_value"))
            self.assertIsNone(item.get("closing_value"))
            self.assertIsNone(item.get("opening_value"))
            self.assertIsNone(item.get("receipts_value"))

    def test_native_peel_accepts_alpha_catalogue_codes(self):
        with patch.dict(
            os.environ, {"STOCK_PDF_WORDS_PEEL_PRODUCT_CODE": "true"}, clear=False
        ):
            item = fields_to_line_item(
                {
                    "product_name": "A00558 HADJOD TAB",
                    "pack": "60'S",
                    "opening_qty": "5",
                    "receipts_qty": "10",
                    "sales_qty": "7",
                    "closing_qty": "8",
                }
            )
        self.assertEqual(item["product_code"], "A00558")
        self.assertEqual(item["product_name"], "HADJOD TAB")


class TestSsaOricQtyFooterMismatchNotMoney(unittest.TestCase):
    def test_mismatched_footer_flags_total_mismatch_without_money(self):
        with patch.dict(
            os.environ,
            {
                "STOCK_ORIC_QTY_KEEP_PRINTED_TOTALS": "true",
                "STOCK_REJECT_IMPLAUSIBLE_FOOTER_QTY_TOTALS": "true",
            },
            clear=False,
        ):
            result = _parse_ps_pharma_statement(KV_ORIC_CODE, "kv_oric.pdf")
        self.assertIsNotNone(result)
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(totals["opening_qty"], 39247.0)
        self.assertEqual(totals["receipts_qty"], 371454.0)
        self.assertEqual(totals["sales_qty"], 428704.0)
        self.assertEqual(totals["closing_qty"], 28205.0)
        self.assertIsNone(totals.get("sales_value"))
        self.assertIsNone(totals.get("closing_value"))
        self.assertTrue(extra.get("TOTAL_MISMATCH"))
        self.assertIn("TOTAL_MISMATCH", extra.get("flags") or [])
        self.assertEqual(extra.get("total_row_source"), "footer_total")
        self.assertIsNone(extra.get("oric_footer_qty_remapped"))
        self.assertFalse(bool(extra.get("has_printed_sales_value")))
        self.assertTrue(extra.get("qty_only"))
        line_sums = extra.get("line_item_qty_sums") or {}
        self.assertEqual(line_sums.get("opening_qty"), 20.0)
        self.assertEqual(line_sums.get("receipts_qty"), 30.0)
        self.assertEqual(line_sums.get("sales_qty"), 27.0)
        self.assertEqual(line_sums.get("closing_qty"), 23.0)
        validation = extra.get("printed_total_validation") or {}
        self.assertTrue(validation.get("compared"))
        self.assertFalse(validation.get("ok"))
        mismatched = validation.get("mismatched") or {}
        self.assertIn("sales_qty", mismatched)
        self.assertEqual(mismatched["sales_qty"]["printed"], 428704.0)
        self.assertEqual(mismatched["sales_qty"]["calculated"], 27.0)

    def test_recon_and_quality_reflect_unresolved_footer_gap(self):
        with patch.dict(
            os.environ,
            {
                "STOCK_ORIC_QTY_KEEP_PRINTED_TOTALS": "true",
                "STOCK_REJECT_IMPLAUSIBLE_FOOTER_QTY_TOTALS": "true",
            },
            clear=False,
        ):
            result = _parse_ps_pharma_statement(KV_ORIC_CODE, "kv_oric.pdf")
        self.assertIsNotNone(result)
        result = apply_stock_reconciliation(result)
        result = apply_universal_sales_qty_value_fallback(result, text=KV_ORIC_CODE)
        extra = result["totals"]["extra"]
        stock_val = extra.get("stock_validation") or {}
        src = extra.get("source_reconciliation") or {}
        fqv = extra.get("footer_qty_validation") or {}
        usqv = (extra.get("universal_sales_qty_value_fallback") or {}).get(
            "validation"
        ) or {}
        self.assertTrue(stock_val.get("row_reconciliation_valid"))
        self.assertFalse(stock_val.get("is_valid"))
        self.assertFalse(stock_val.get("footer_qty_valid"))
        self.assertFalse(fqv.get("is_valid"))
        self.assertFalse(src.get("is_valid"))
        self.assertTrue(usqv.get("unresolved"))
        quality = evaluate_extraction_quality(result)
        self.assertEqual(quality.get("quality"), "poor")
        self.assertLess(int(quality.get("score") or 0), 100)
        self.assertIn("footer_vs_line_qty_mismatch", quality.get("reasons") or [])
        self.assertIn("source_reconciliation_failed", quality.get("reasons") or [])
        self.assertFalse(quality.get("should_fallback"))


if __name__ == "__main__":
    unittest.main()

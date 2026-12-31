"""Printed qty and sales totals must survive merged fallbacks and repairs."""

from __future__ import annotations

import unittest
from pathlib import Path

from services.agm_parsers import pdf_general_footer_correction, pdf_sparse_text_fallback
from services.sales_statement_extractor import _drop_printed_total_rows


JANTA = Path(
    "/root/extraction_work/golden_corpus_4504/fix_pack_extraction_fix_pack_clean_part01/34519_JANTA_Nov-26_.pdf"
)
SWIL_24691 = Path(
    "/root/extraction_work/golden_corpus_4504/quality_quality_oct_2026-12-08/24691_1.pdf"
)
SSA_27339 = Path(
    "/root/extraction_work/golden_corpus_4504/quality_quality_oct_2026-12-08/27339_1.pdf"
)


def _qty_row(name: str, opening: float, receipts: float, sales: float, closing: float) -> dict:
    return {
        "product_name": name,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
        "sales_value": None,
    }


class SparseFallbackKeepsPrintedQtyTests(unittest.TestCase):
    def test_qty_columns_already_read_are_not_replaced(self):
        items = [
            _qty_row(f"PRODUCT {i}", 1.0, 0.0, 0.0, 1.0)
            for i in range(6)
        ]
        items[0] = _qty_row("ASHWAGANDHA TABLETS 60 S INDIA", 0.0, 60.0, 10.0, 50.0)
        result = {
            "line_items": items,
            "totals": {"sales_qty": 10.0, "sales_value": None, "extra": {}},
        }
        out = pdf_sparse_text_fallback(result, b"%PDF-1.4", "qty.pdf")
        self.assertEqual(out["line_items"][0]["receipts_qty"], 60.0)
        self.assertEqual(out["line_items"][0]["sales_qty"], 10.0)
        self.assertEqual(out["line_items"][0]["closing_qty"], 50.0)
        self.assertFalse((out.get("totals") or {}).get("extra", {}).get("sparse_text_fallback"))

    @unittest.skipUnless(SSA_27339.exists(), "27339 SSA fixture missing")
    def test_four_column_ssa_is_not_parsed_as_s5(self):
        result = {
            "line_items": [
                {"product_name": "LIV.", "opening_qty": 0.0, "sales_qty": 0.0, "closing_qty": 0.0},
                {"product_name": "STOCK & SALES ANALYSIS ZEAL", "opening_qty": 1.0, "sales_qty": -2026.0, "closing_qty": -10.0},
            ],
            "totals": {"sales_value": 31.0, "extra": {}},
        }
        out = pdf_sparse_text_fallback(result, SSA_27339.read_bytes(), SSA_27339.name)
        names = [str(it.get("product_name") or "") for it in out.get("line_items") or []]
        self.assertNotIn("AACTARIL SOAP 75G INDIA", names)
        self.assertEqual(len(out.get("line_items") or []), 2)


class PrintedTotalDropKeepsProductRowsTests(unittest.TestCase):
    def test_mid_list_product_equal_to_sum_above_is_kept(self):
        result = {
            "line_items": [
                _qty_row("AACTARIL SOAP", 0.0, 0.0, 0.0, 0.0),
                _qty_row("ABANA TABS", 1.0, 0.0, 0.0, 1.0),
                _qty_row("ALTHEA LOTION", 0.0, 0.0, 0.0, 0.0),
                _qty_row("CLARINA ANTI ACNE CREAM 30g", 1.0, 0.0, 0.0, 1.0),
                _qty_row("DIABECON TABS", 0.0, 1000.0, 0.0, 1000.0),
            ],
            "totals": {"extra": {}},
        }
        # Make CLARINA equal the opening/closing sum of the rows above.
        result["line_items"][0]["opening_qty"] = 0.0
        result["line_items"][0]["closing_qty"] = 0.0
        out = _drop_printed_total_rows(result, "radha.pdf")
        names = [it["product_name"] for it in out["line_items"]]
        self.assertIn("CLARINA ANTI ACNE CREAM 30g", names)
        self.assertEqual(len(names), 5)

    def test_named_total_row_is_still_dropped(self):
        result = {
            "line_items": [
                _qty_row("AACTARIL SOAP", 1.0, 0.0, 0.0, 1.0),
                _qty_row("ABANA TABS", 2.0, 0.0, 1.0, 1.0),
                _qty_row("ALTHEA LOTION", 3.0, 0.0, 1.0, 2.0),
                {
                    "product_name": "TOTAL",
                    "opening_qty": 6.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 2.0,
                    "closing_qty": 4.0,
                },
            ],
            "totals": {"extra": {}},
        }
        out = _drop_printed_total_rows(result, "total.pdf")
        names = [it["product_name"] for it in out["line_items"]]
        self.assertEqual(names, ["AACTARIL SOAP", "ABANA TABS", "ALTHEA LOTION"])


class FooterCorrectionKeepsPrintedSalesTests(unittest.TestCase):
    @unittest.skipUnless(JANTA.exists(), "footer fixture optional")
    def test_printed_sales_total_is_not_replaced_by_another_column(self):
        # Use a tiny synthetic PDF-less call only when a real statement is present
        # so pdfplumber can open bytes. The keep rule returns before scanning
        # only after a footer is found, so this checks the public function on a
        # statement whose line sales already match the stored total.
        items = [
            {"product_name": "AACTARIL SOAP", "sales_value": 1577.16, "sales_qty": 18.0},
            {"product_name": "ABANA TAB", "sales_value": 1173.34, "sales_qty": 7.0},
        ]
        stored = 1577.16 + 1173.34
        result = {
            "line_items": items,
            "totals": {"sales_value": stored, "extra": {}},
        }
        # JANTA has no sales-value footer; the function must leave the stored total.
        out = pdf_general_footer_correction(result, JANTA.read_bytes(), JANTA.name)
        self.assertAlmostEqual(float(out["totals"]["sales_value"]), stored, places=2)

    @unittest.skipUnless(SWIL_24691.exists(), "24691 statement missing")
    def test_swil_grand_total_does_not_replace_printed_sales_value(self):
        stored = 452176.63
        result = {
            "line_items": [
                {"product_name": "AACTARIL SOAP", "sales_value": stored, "sales_qty": 2849.0},
            ],
            "totals": {"sales_value": stored, "extra": {}},
        }
        out = pdf_general_footer_correction(result, SWIL_24691.read_bytes(), SWIL_24691.name)
        self.assertAlmostEqual(float(out["totals"]["sales_value"]), stored, places=2)


if __name__ == "__main__":
    unittest.main()

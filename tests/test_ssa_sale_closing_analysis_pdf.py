"""Regression tests for STOCK & SALES ANALYSIS (<===SALE===> <==CLOSING==>) PDFs."""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

import fitz

from services.sales_statement_extractor import (
    _free_cols_needs_remap,
    extract_sales_statement,
)
from services.stock_header_resolver import normalize_header
from services.stock_native_tables import from_pdf_words


def _build_sale_closing_pdf_bytes() -> bytes:
    """Build a synthetic 1-page monospace PDF matching PAUL & CO. / HIMALAYA layout."""
    lines = [
        "                                   ACME DISTRIBUTORS",
        "                  BANK HDFC A/C-11112222333344 IFSC HDFC0001234",
        "                  BANK HDFC A/C-11112222333344 IFSC HDFC0001234",
        "         12 MARKET ROAD, NORTH BLOCK, MALDA, WEST BENGAL",
        "               Phone : 9000000000 E-Mail : test@example.com",
        "                             GSTIN : 19ABCDE1234F1Z5",
        "   STOCK & SALES ANALYSIS  (THE HIMALAYA DRUG(ZANDRA)) 01-10-2026 - 31-10-2026",
        "--------------------------------------------------------------------------------",
        "                                                  <===SALE===>   <==CLOSING==>",
        "ITEM DESCRIPTION                                  QTY.   VALUE    QTY.   VALUE",
        "--------------------------------------------------------------------------------",
        "BONNISAN 100ML SYP         100 ML          Pcs       5     333      56    3366",
        "BONNISPAZ DROPS            15ML            PC        0       0      44    2229",
        "EVECARE FORTE TABLETS      3*10'S          PCS      32    2297      69    4474",
        "EVECARE SYP 450ML          400ML           PC       24    5817      37    8197",
        "GERIFORTE SYP.             200ML           PH        0       0      17    2469",
        "LIV 52 DS 100ML SUGER FREE 100ML           PCS       0       0       2     247",
        "SPEMAN TAB.                60 TAB          Pcs      12    2200     109   18258",
        "--------------------------------------------------------------------------------",
        "TOTAL                                               73   10647     334   39240",
        "--------------------------------------------------------------------------------",
    ]
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 45.0
    for ln in lines:
        page.insert_text((20.0, y), ln, fontname="cour", fontsize=11.0)
        y += 10.5
    data = doc.tobytes()
    doc.close()
    return data


class TestSsaSaleClosingAnalysisPdf(unittest.TestCase):
    def test_extracts_all_rows_metadata_totals_and_passes_validation(self):
        pdf_bytes = _build_sale_closing_pdf_bytes()
        with patch.dict(
            os.environ, {"STOCK_EXTRACTION_CACHE_ENABLED": "false"}, clear=False
        ):
            t0 = time.perf_counter()
            res = extract_sales_statement(pdf_bytes, "sample_ssa_sc.pdf")
            elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 5.0)
        self.assertEqual(res["stockist_name"], "ACME DISTRIBUTORS")
        self.assertEqual(
            res["stockist_address"],
            "12 MARKET ROAD, NORTH BLOCK, MALDA, WEST BENGAL",
        )
        self.assertEqual(res["company_name"], "THE HIMALAYA DRUG(ZANDRA)")
        self.assertEqual(res["report_title"], "STOCK & SALES ANALYSIS")
        self.assertEqual(res["period_from"], "2026-10-01")
        self.assertEqual(res["period_to"], "2026-10-31")

        items = res["line_items"]
        self.assertEqual(len(items), 7)

        by_name = {it["product_name"]: it for it in items}
        self.assertIn("BONNISAN 100ML SYP", by_name)
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["packing"], "100 ML")
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["extra"]["unit"], "PCS")
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["sales_qty"], 5.0)
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["sales_value"], 333.0)
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["closing_qty"], 56.0)
        self.assertEqual(by_name["BONNISAN 100ML SYP"]["closing_value"], 3366.0)
        self.assertIsNone(by_name["BONNISAN 100ML SYP"]["opening_qty"])
        self.assertIsNone(by_name["BONNISAN 100ML SYP"]["receipts_qty"])

        # Product name holding 450ML keeps 450ML in name and 400ML as packing.
        evecare = by_name["EVECARE SYP 450ML"]
        self.assertEqual(evecare["packing"], "400ML")
        self.assertEqual(evecare["sales_qty"], 24.0)
        self.assertEqual(evecare["sales_value"], 5817.0)
        self.assertEqual(evecare["closing_qty"], 37.0)
        self.assertEqual(evecare["closing_value"], 8197.0)

        # Zero-sale rows (e.g. PH unit) are kept and marked VALID.
        geri = by_name["GERIFORTE SYP."]
        self.assertEqual(geri["packing"], "200ML")
        self.assertEqual(geri["extra"]["unit"], "PH")
        self.assertEqual(geri["sales_qty"], 0.0)
        self.assertEqual(geri["closing_qty"], 17.0)
        self.assertEqual(geri["extra"]["row_status"], "VALID")

        liv = by_name["LIV 52 DS 100ML SUGER FREE"]
        self.assertEqual(liv["packing"], "100ML")
        self.assertEqual(liv["closing_qty"], 2.0)

        totals = res["totals"]
        extra = totals["extra"]
        self.assertIsNone(totals.get("opening_qty"))
        self.assertIsNone(totals.get("receipts_qty"))
        self.assertEqual(totals["sales_value"], 10647.0)
        self.assertEqual(totals["closing_value"], 39240.0)
        self.assertEqual(extra["sales_qty"], 73.0)
        self.assertEqual(extra["closing_qty"], 334.0)
        self.assertEqual(extra["extraction_method"], "ssa_sale_closing_analysis")
        self.assertEqual(extra["stock_identity_kind"], "sale_closing_only")
        self.assertIsNone(extra.get("gemini_calls"))
        self.assertTrue(extra["financial_validation"]["is_valid"])
        self.assertTrue(extra["source_reconciliation"]["is_valid"])
        self.assertTrue(extra["stock_validation"]["is_valid"])
        self.assertEqual(extra["stock_reconciliation_fail_count"], 0)

    def test_native_header_normalizes_arrows_and_keeps_two_group_five_cols(self):
        self.assertEqual(normalize_header("<===SALE===>"), "sale")
        self.assertEqual(normalize_header("<==CLOSING==>"), "closing")

        class _FakePage:
            width = 595.0

            def extract_words(self, **kwargs):
                return [
                    {"text": "<===SALE===>", "x0": 350.0, "x1": 430.0, "top": 100.0, "bottom": 110.0},
                    {"text": "<==CLOSING==>", "x0": 450.0, "x1": 535.0, "top": 100.0, "bottom": 110.0},
                    {"text": "ITEM", "x0": 20.0, "x1": 47.0, "top": 111.0, "bottom": 121.0},
                    {"text": "DESCRIPTION", "x0": 54.0, "x1": 126.0, "top": 111.0, "bottom": 121.0},
                    {"text": "QTY.", "x0": 350.0, "x1": 377.0, "top": 111.0, "bottom": 121.0},
                    {"text": "VALUE", "x0": 397.0, "x1": 430.0, "top": 111.0, "bottom": 121.0},
                    {"text": "QTY.", "x0": 456.0, "x1": 483.0, "top": 111.0, "bottom": 121.0},
                    {"text": "VALUE", "x0": 502.0, "x1": 535.0, "top": 111.0, "bottom": 121.0},
                    {"text": "BONNISAN", "x0": 20.0, "x1": 80.0, "top": 130.0, "bottom": 140.0},
                    {"text": "5", "x0": 370.0, "x1": 377.0, "top": 130.0, "bottom": 140.0},
                    {"text": "333", "x0": 410.0, "x1": 430.0, "top": 130.0, "bottom": 140.0},
                    {"text": "56", "x0": 469.0, "x1": 483.0, "top": 130.0, "bottom": 140.0},
                    {"text": "3366", "x0": 509.0, "x1": 535.0, "top": 130.0, "bottom": 140.0},
                ]

        class _FakePdf:
            pages = [_FakePage()]

        built = from_pdf_words(_FakePdf())
        headers = built["header_cells"]
        self.assertEqual(len(headers), 5)
        paired_labels = [
            f"{h.get('text') or ''} {h.get('subheader_text') or ''}".strip()
            for h in headers
        ]
        self.assertEqual(
            paired_labels,
            [
                "ITEM DESCRIPTION",
                "<===SALE===> QTY.",
                "<===SALE===> VALUE",
                "<==CLOSING==> QTY.",
                "<==CLOSING==> VALUE",
            ],
        )

    def test_free_cols_needs_remap_skips_opening_check_for_sale_closing_only(self):
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "company_name": "THE HIMALAYA DRUG(ZANDRA)",
            "line_items": [
                {
                    "product_name": f"PROD {i}",
                    "opening_qty": None,
                    "receipts_qty": None,
                    "sales_qty": 10.0 + i,
                    "sales_value": 100.0 + i * 10,
                    "closing_qty": 20.0 + i,
                    "closing_value": 200.0 + i * 10,
                }
                for i in range(6)
            ],
            "totals": {"extra": {"stock_identity_kind": "sale_closing_only"}},
        }
        self.assertIsNone(_free_cols_needs_remap(result))


if __name__ == "__main__":
    unittest.main()

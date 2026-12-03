"""Company [Detail] OP QTY/AMT + CLOSING Q/AMT PDF parser & regression tests."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

import fitz

from services.sales_statement_extractor import (
    _is_company_detail_op_closing_pdf_text,
    extract_sales_statement,
)
from services.stock_native_resolver import (
    apply_lms_nearexp_pdf_fallback,
    apply_sales_total_value_recovery_fallback,
    apply_universal_stock_footer_financials,
    extract_sales_total_value_from_text,
    force_total_value_into_line_sales_sum,
)

LIVE_PDF = Path(
    r"C:\Users\adity\Downloads\ZA_2026_October_0000707074_2026_10_ZA_04_275_11112026075056.pdf"
)


def _make_pdf_bytes(pages_lines: list[list[str]]) -> bytes:
    """Build a synthetic multi-page monospaced text PDF for unit tests."""
    doc = fitz.open()
    for lines in pages_lines:
        page = doc.new_page(width=595, height=841)
        y = 50
        for ln in lines:
            page.insert_text((30, y), ln, fontname="cour", fontsize=9)
            y += 14
    try:
        return doc.tobytes()
    finally:
        doc.close()


class TestCompanyDetailOpClosingPdf(unittest.TestCase):
    def setUp(self):
        self._prev_cache = os.environ.get("ENABLE_EXTRACTION_CACHE")
        os.environ["ENABLE_EXTRACTION_CACHE"] = "false"

    def tearDown(self):
        if self._prev_cache is None:
            os.environ.pop("ENABLE_EXTRACTION_CACHE", None)
        else:
            os.environ["ENABLE_EXTRACTION_CACHE"] = self._prev_cache

    def test_gate_accepts_company_detail_and_rejects_summary(self):
        detail = (
            "JAY AGENCY\n"
            "Sales & Stock Statement Company [Detail] From : 01/10/26 To 03/11/26\n"
            "NO PRODUCT / COMPANY OP QTY OP AMT CLOSING Q CLOSING AMT\n"
        )
        summary = (
            "SHRI DEEPAK PHARMA\n"
            "Sales & Stock Statement Company [Summary] From : 01/09/26 To 30/09/26\n"
            "NO PRODUCT / COMPANY OP QTY OP AMT IN QTY IN AMT OUT QTY OUT AMT CL QTY CL AMT\n"
        )
        self.assertTrue(_is_company_detail_op_closing_pdf_text(detail))
        self.assertFalse(_is_company_detail_op_closing_pdf_text(summary))

    def test_stvr_does_not_map_op_amt_as_sales_value(self):
        text = (
            "JAY AGENCY\n"
            "Sales & Stock Statement Company [Detail] From : 01/10/26 To 03/11/26\n"
            "NO PRODUCT / COMPANY OP QTY OP AMT CLOSING Q CLOSING AMT\n"
            "4514 CLARINA ANTI ACNE CREAM 40.0 5187.20 37.0 4798.16\n"
            "GRAND TOTAL : 1223195.96 1362685.60\n"
        )
        recovered = extract_sales_total_value_from_text(text)
        self.assertIsNone(recovered.get("sales_value"))
        self.assertEqual(recovered.get("closing_value"), 1362685.60)

    def test_synthetic_pdf_derives_sales_and_receipts_without_total_leak(self):
        pdf_bytes = _make_pdf_bytes(
            [
                [
                    "JAY AGENCY",
                    "G-29 MAHIMA PALACE, PATNA-4",
                    "06122300340(O) Page : 1 Of 2",
                    "Sales & Stock Statement Company [Detail] From : 01/10/26 To 03/11/26",
                    "NO   PRODUCT / COMPANY              OP QTY     OP AMT  CLOSING Q  CLOSING AMT",
                    "     HIMALAY ZEAL [3049]",
                    "4729 BAEL TAB                          0.0       0.00        0.0         0.00",
                    "4514 CLARINA ANTI ACNE CREAM          40.0    5187.20       37.0      4798.16",
                    "4517 GASEX SC TAB                      0.0       0.00       91.0     12661.74",
                    "     TOTAL :                                  5187.20                17459.90",
                    "Page 1 of 2",
                ],
                [
                    "JAY AGENCY",
                    "G-29 MAHIMA PALACE, PATNA-4",
                    "Sales & Stock Statement Company [Detail] From : 01/10/26 To 03/11/26",
                    "NO   PRODUCT / COMPANY              OP QTY     OP AMT  CLOSING Q  CLOSING AMT",
                    "     HIMALAYA HERBAL [3036]",
                    "4680 ARJUNA CAP                       44.0    7474.72       43.0      7304.84",
                    "5295 AYURSLIM CAP                      1.0     215.87        1.0       215.87",
                    "     TOTAL :                                  7690.59                 7520.71",
                    "     GRAND TOTAL :                           12877.79                24980.61",
                    "Page 2 of 2",
                ],
            ]
        )

        result = extract_sales_statement(pdf_bytes, "company_detail_synthetic.pdf")
        result = apply_lms_nearexp_pdf_fallback(result, file_bytes=pdf_bytes)
        result = apply_universal_stock_footer_financials(result, file_bytes=pdf_bytes)
        result = apply_sales_total_value_recovery_fallback(result, file_bytes=pdf_bytes)
        result = force_total_value_into_line_sales_sum(result)

        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "company_detail_op_closing_pdf")
        self.assertEqual(extra.get("layout"), "company_detail_op_closing")
        self.assertEqual(result.get("stockist_name"), "JAY AGENCY")
        self.assertEqual(result.get("period_from"), "2026-10-01")
        self.assertEqual(result.get("period_to"), "2026-11-03")

        items = result.get("line_items") or []
        self.assertEqual(len(items), 5)
        names = [it.get("product_name") for it in items]
        self.assertNotIn("G-29 MAHIMA PALACE, PATNA-4", names)
        self.assertFalse(any("TOTAL" in str(n) or "5187.20" in str(n) for n in names))

        by_code = {it["product_code"]: it for it in items}
        clarina = by_code["4514"]
        self.assertEqual(clarina["opening_qty"], 40.0)
        self.assertEqual(clarina["opening_value"], 5187.20)
        self.assertEqual(clarina["closing_qty"], 37.0)
        self.assertEqual(clarina["closing_value"], 4798.16)
        self.assertEqual(clarina["sales_qty"], 3.0)
        self.assertEqual(clarina["sales_value"], 389.04)
        self.assertEqual(clarina["receipts_qty"], 0.0)
        self.assertEqual(clarina["receipts_value"], 0.0)

        gasex = by_code["4517"]
        self.assertEqual(gasex["sales_qty"], 0.0)
        self.assertEqual(gasex["sales_value"], 0.0)
        self.assertEqual(gasex["receipts_qty"], 91.0)
        self.assertEqual(gasex["receipts_value"], 12661.74)

        totals = result["totals"]
        self.assertEqual(totals["sales_qty"], 4.0)
        self.assertEqual(totals["sales_value"], 558.92)
        self.assertEqual(totals["closing_qty"], 172.0)
        self.assertEqual(totals["closing_value"], 24980.61)
        self.assertEqual(extra["opening_value"], 12877.79)
        self.assertEqual(extra["receipts_qty"], 91.0)
        self.assertEqual(extra["receipts_value"], 12661.74)
        self.assertEqual(extra["line_sales_value_sum"], 558.92)
        self.assertEqual(extra.get("stock_identity_fail_count"), 0)

    @unittest.skipUnless(LIVE_PDF.is_file(), "live Jay Agency Company [Detail] PDF missing")
    def test_live_jay_agency_pdf(self):
        raw = LIVE_PDF.read_bytes()
        result = extract_sales_statement(raw, LIVE_PDF.name)
        result = apply_lms_nearexp_pdf_fallback(result, file_bytes=raw)
        result = apply_universal_stock_footer_financials(result, file_bytes=raw)
        result = apply_sales_total_value_recovery_fallback(result, file_bytes=raw)
        result = force_total_value_into_line_sales_sum(result)

        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "company_detail_op_closing_pdf")
        self.assertEqual(extra.get("layout"), "company_detail_op_closing")
        self.assertEqual(result.get("stockist_name"), "JAY AGENCY")
        self.assertEqual(result.get("period_from"), "2026-10-01")
        self.assertEqual(result.get("period_to"), "2026-11-03")

        items = result.get("line_items") or []
        self.assertEqual(len(items), 241)

        totals = result["totals"]
        self.assertEqual(totals["sales_qty"], 1802.0)
        self.assertEqual(totals["sales_value"], 257801.47)
        self.assertEqual(totals["closing_qty"], 9289.0)
        self.assertEqual(totals["closing_value"], 1362685.60)
        self.assertEqual(extra["opening_qty"], 8463.0)
        self.assertEqual(extra["opening_value"], 1223195.96)
        self.assertEqual(extra["receipts_qty"], 2628.0)
        self.assertEqual(extra["receipts_value"], 397291.11)
        self.assertEqual(extra["line_sales_qty_sum"], 1802.0)
        self.assertEqual(extra["line_sales_value_sum"], 257801.47)
        self.assertEqual(extra["line_closing_qty_sum"], 9289.0)
        self.assertEqual(extra["line_closing_value_sum"], 1362685.60)
        self.assertNotEqual(totals["sales_value"], extra["opening_value"])
        self.assertEqual(extra.get("stock_identity_fail_count"), 0)
        self.assertEqual(extra.get("stock_reconciliation_fail_count"), 0)


if __name__ == "__main__":
    unittest.main()

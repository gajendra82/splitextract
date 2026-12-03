"""Saleable Stock Report Excel: Company Total vs Firm Total selection.

Layout family (not stockist-named): Particular|Packing|Opn/Rec/Issue/Bal ×
(Q+F)|Amt(Q+F) with both Company Total and Firm Total footer rows. Product
rows match Company Total; Firm Total is preserved separately and must not
overwrite primary statement totals.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from services.sales_statement_extractor import (
    _ensure_stock_qty_value_fields,
    _xls_fill_from_rows,
    empty_result,
)
from services.extraction_quality import assess_extraction_quality
from services.stock_reconciliation import apply_stock_reconciliation


HEADERS_PARENT = [
    "Particular",
    "Packing",
    "Opn",
    "Opn",
    "Rec",
    "Rec",
    "Issue",
    "Issue",
    "Bal",
    "Bal",
]
HEADERS_CHILD = [
    "",
    "",
    "(Q+F)",
    "Amt(Q+F)",
    "(Q+F)",
    "Amt(Q+F)",
    "(Q+F)",
    "Amt(Q+F)",
    "(Q+F)",
    "Amt(Q+F)",
]


def _rows() -> List[List[Any]]:
    return [
        ["Saleable Stock Report"],
        ["(From 01/10/2026 To 30/10/2026)"],
        HEADERS_PARENT,
        HEADERS_CHILD,
        ["ABANA TAB", "60TAB", 167.0, 23554.43, None, None, 14.0, 1983.67, 153.0, 21570.76],
        ["AMALAKI CAP", "60CAP", 74.0, 15091.38, None, None, 0.0, 0.0, 74.0, 15091.38],
        # Blank Rec qty/value + blank Bal amt + blank Opn amt.
        ["HIOWNA ADULT VANILLA", "200GM", 1.0, None, None, None, 0.0, 0.0, 1.0, None],
        ["LIV 52 TAB", "100TAB", 536.0, 77259.05, 800.0, 120664.0, 693.0, 101594.97, 643.0, 96328.08],
        # Company Total matches the four product rows above.
        [
            "Company Total",
            "",
            778.0,
            115904.86,
            800.0,
            120664.0,
            707.0,
            103578.64,
            871.0,
            132990.22,
        ],
        # Firm Total is larger (other companies) — must not become primary.
        [
            "Firm Total",
            "",
            17949.0,
            2530885.77,
            1560.0,
            191382.54,
            4709.0,
            661086.23,
            14800.0,
            2061182.1,
        ],
    ]


class TestSaleableCompanyFirmXlsTotals(unittest.TestCase):
    def _extract(self) -> Dict[str, Any]:
        rows = _rows()
        result = empty_result("saleable_company_firm.xlsx", "xlsx")
        formats = [[None] * 10 for _ in rows]
        return _xls_fill_from_rows(result, rows, formats, "Sheet1")

    def test_prefers_company_total_matching_line_items(self):
        result = self._extract()
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra.get("total_row_source"), "xls_company_total")
        self.assertIn("COMPANY", str(extra.get("total_row_label") or "").upper())
        self.assertEqual(totals.get("sales_qty"), 707.0)
        self.assertEqual(totals.get("closing_qty"), 871.0)
        self.assertEqual(totals.get("sales_value"), 103578.64)
        self.assertEqual(totals.get("closing_value"), 132990.22)
        self.assertEqual(extra.get("opening_qty"), 778.0)
        self.assertEqual(extra.get("receipts_qty"), 800.0)
        # Firm must not win primary totals.
        self.assertNotEqual(totals.get("sales_qty"), 4709.0)
        self.assertNotEqual(extra.get("opening_qty"), 17949.0)

    def test_firm_total_preserved_separately(self):
        result = self._extract()
        extra = result["totals"]["extra"]
        company = extra.get("company_total") or {}
        firm = extra.get("firm_total") or {}
        self.assertEqual(company.get("sales_qty"), 707.0)
        self.assertEqual(firm.get("sales_qty"), 4709.0)
        self.assertEqual(firm.get("opening_qty"), 17949.0)
        self.assertEqual(firm.get("closing_value"), 2061182.1)

    def test_line_sums_validate_against_company_total(self):
        result = self._extract()
        extra = result["totals"]["extra"]
        self.assertFalse(extra.get("TOTAL_MISMATCH"))
        validation = extra.get("printed_total_validation") or {}
        self.assertTrue(validation.get("compared"))
        self.assertTrue(validation.get("ok"))
        self.assertEqual(validation.get("selected"), "xls_company_total")
        self.assertEqual(extra.get("line_sales_qty_sum"), 707.0)
        self.assertEqual(extra.get("line_closing_qty_sum"), 871.0)

    def test_blank_cells_stay_null_not_zero(self):
        result = self._extract()
        hiowna = next(
            i
            for i in result["line_items"]
            if "HIOWNA" in str(i.get("product_name") or "").upper()
        )
        self.assertIsNone(hiowna.get("receipts_qty"))
        self.assertIsNone(hiowna.get("purchase_qty"))
        self.assertIsNone((hiowna.get("extra") or {}).get("receipts_value"))
        self.assertIsNone((hiowna.get("extra") or {}).get("opening_value"))
        self.assertIsNone(hiowna.get("closing_value"))
        # Printed Issue 0.0 stays zero.
        self.assertEqual(hiowna.get("sales_qty"), 0.0)
        self.assertEqual(hiowna.get("sales_value"), 0.0)
        fs = (hiowna.get("extra") or {}).get("field_source") or {}
        self.assertEqual(fs.get("receipts_qty"), "missing")
        self.assertEqual(fs.get("purchase_qty"), "missing")
        self.assertEqual(fs.get("closing_value"), "missing")

        # Survive ensure/legacy null→0 normalization when field_source=missing.
        ensured = _ensure_stock_qty_value_fields(result)
        hi2 = next(
            i
            for i in ensured["line_items"]
            if "HIOWNA" in str(i.get("product_name") or "").upper()
        )
        self.assertIsNone(hi2.get("receipts_qty"))
        self.assertIsNone(hi2.get("purchase_qty"))
        self.assertIsNone(hi2.get("closing_value"))
        self.assertIsNone(hi2.get("opening_value"))

        # Recon uses 0 for blank Rec math; source nulls stay null (not overwritten).
        from services.stock_reconciliation import reconcile_row

        recon = reconcile_row(hi2)
        self.assertEqual(recon.get("purchase_qty"), 0.0)
        self.assertEqual(recon.get("purchase_qty_source"), "blank")
        self.assertTrue(recon.get("valid"))
        self.assertIsNone(hi2.get("receipts_qty"))
        self.assertIsNone(hi2.get("purchase_qty"))
        self.assertFalse(hi2.get("extra", {}).get("reconciliation_failed"))

    def test_no_missing_footer_financials_when_company_total_present(self):
        result = self._extract()
        result = apply_stock_reconciliation(result, request_id="t", page=1)
        quality = assess_extraction_quality(result)
        self.assertNotIn("missing_footer_financials", quality.get("reasons") or [])
        extra = result["totals"]["extra"]
        self.assertTrue(extra.get("footer_financial_complete"))
        sv = extra.get("stock_validation") or {}
        self.assertTrue(sv.get("is_valid"))
        self.assertEqual(sv.get("extracted_sales_qty"), 707.0)
        self.assertEqual(sv.get("extracted_closing"), 871.0)
        # Must not mix Firm sales into company-level validation.
        self.assertNotEqual(sv.get("extracted_sales_qty"), 4709.0)


if __name__ == "__main__":
    unittest.main()

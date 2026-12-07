"""Opening|Purchase Free|Sales Free|Exp/Dmg|Shortage|Closing Amt stacked text.

Neo Soft Stock Statement Report: ten qty/money cells after product; no line
sales_value. Sales qty must come from the Sales column (index 4), not Closing.
"""

from __future__ import annotations

import os
import unittest

from services.sales_statement_extractor import (
    _is_stock_statement_purchase_free_shortage_text,
    _parse_stock_statement_purchase_free_shortage_text,
)
from services.stock_native_resolver import (
    apply_sales_total_value_recovery_fallback,
    apply_universal_stock_footer_financials,
    extract_universal_stock_footer_financials,
)

_SAMPLE = """
SHREE HARI MEDICAL AGENCY
PLOT NO 7,PART-1,1ST FLOOR
From:01/10/2026 To:31/10/2026
Stock Statement Report
Non Moving Products For 90 days
Product
Opening
Purchase Purchase
Free
Total
Sales
Sales
Free
Exp/Dmg Shortage
Closing
Stock
Closing
Amt.
HIMALAYA(ZANDRA)
ARJUNA TABLET-60 TAB
91
0
0
91
88
0
0
0
3
661.92
BONNISAN DROP-30ML
228
0
0
228
60
3
1
0
165
10921.35
BONNISAN LIQUID-100ML
469
0
0
469
27
1
0
0
441
26504.10
BRESOL SYP-200ML
79
112
0
191
43
1
0
0
147
21345.87
Powered by Neo Soft
""".strip()


class StockStatementPurchaseFreeShortageTests(unittest.TestCase):
    def test_gate_fingerprint(self):
        self.assertTrue(_is_stock_statement_purchase_free_shortage_text(_SAMPLE))
        self.assertFalse(
            _is_stock_statement_purchase_free_shortage_text(
                "STOCK STATEMENT\nPRODUCT OPEN PUR. RETURN PUR.RET SALES CLOSE\n"
            )
        )
        self.assertFalse(
            _is_stock_statement_purchase_free_shortage_text(
                "Stock Statement Report\nOpening Purchase Sales Closing\n"
            )
        )

    def test_parse_sales_qty_not_closing_amt(self):
        result = _parse_stock_statement_purchase_free_shortage_text(
            _SAMPLE, "shree_hari.pdf"
        )
        self.assertIsNotNone(result)
        assert result is not None
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(
            extra.get("extraction_method"), "stock_statement_purchase_free_shortage"
        )
        self.assertEqual(extra.get("layout"), "stock_statement_purchase_free_shortage")
        # Sample has no Amount Total band — aggregate sales_value stays missing.
        self.assertTrue(extra.get("no_sales_value"))
        self.assertFalse(extra.get("has_printed_sales_value"))
        self.assertIsNone(result["totals"].get("sales_value"))

        bonni = next(
            it
            for it in result["line_items"]
            if "BONNISAN DROP" in (it.get("product_name") or "").upper()
        )
        self.assertEqual(bonni["opening_qty"], 228.0)
        self.assertEqual(bonni["receipts_qty"], 0.0)
        self.assertEqual(bonni["sales_qty"], 60.0)
        self.assertEqual(bonni["closing_qty"], 165.0)
        self.assertIsNone(bonni["sales_value"])
        self.assertEqual(bonni["closing_value"], 10921.35)
        self.assertEqual(bonni["packing"], "30ML")
        self.assertEqual((bonni.get("extra") or {}).get("sales_free_qty"), 3.0)
        self.assertEqual((bonni.get("extra") or {}).get("expiry_damage_qty"), 1.0)
        self.assertEqual(
            (bonni.get("extra") or {}).get("field_source", {}).get("sales_value"),
            "missing",
        )

        bresol = next(
            it
            for it in result["line_items"]
            if "BRESOL SYP" in (it.get("product_name") or "").upper()
        )
        self.assertEqual(bresol["opening_qty"], 79.0)
        self.assertEqual(bresol["receipts_qty"], 112.0)
        self.assertEqual(bresol["sales_qty"], 43.0)
        self.assertEqual(bresol["closing_qty"], 147.0)
        self.assertEqual(bresol["closing_value"], 21345.87)

        arjuna = next(
            it
            for it in result["line_items"]
            if "ARJUNA" in (it.get("product_name") or "").upper()
        )
        self.assertEqual(arjuna["sales_qty"], 88.0)
        self.assertEqual(arjuna["closing_qty"], 3.0)
        self.assertEqual(arjuna["closing_value"], 661.92)

    def test_amount_total_footer_fills_sales_value(self):
        text = (
            _SAMPLE
            + "\nQty Total:\n8230\n3837\n12067\n10001\n31\n56\n-1\n2040 246757.61\n"
            "Amount Total:\n1215582\n735020\n1950603\n1700136\n4718\n6419\n-237\n"
            "246758 246757.61\n"
        )
        result = _parse_stock_statement_purchase_free_shortage_text(
            text, "shree_hari.pdf"
        )
        self.assertIsNotNone(result)
        assert result is not None
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(result["totals"]["sales_value"], 1700136.0)
        self.assertEqual(result["totals"]["closing_value"], 246757.61)
        self.assertEqual(result["totals"]["opening_value"], 1215582.0)
        self.assertTrue(extra.get("has_printed_sales_value"))
        self.assertEqual(extra.get("total_row_source"), "amount_total_footer")
        # Line rows still have no Sales Value column.
        bonni = next(
            it
            for it in result["line_items"]
            if "BONNISAN DROP" in (it.get("product_name") or "").upper()
        )
        self.assertIsNone(bonni["sales_value"])
        self.assertEqual(bonni["sales_qty"], 60.0)

    def test_trailing_closing_amt_not_lms_footer(self):
        footer = extract_universal_stock_footer_financials(_SAMPLE)
        self.assertNotEqual(footer.get("source"), "lms_nearexp_money_footer")
        self.assertIsNone(footer.get("sales_value"))

    def test_post_processors_keep_line_sales_value_missing(self):
        result = _parse_stock_statement_purchase_free_shortage_text(
            _SAMPLE, "shree_hari.pdf"
        )
        assert result is not None
        result = apply_universal_stock_footer_financials(result, text=_SAMPLE)
        result = apply_sales_total_value_recovery_fallback(result, text=_SAMPLE)
        # No Amount Total in sample — stay missing (do not invent from qty).
        self.assertIsNone(result["totals"].get("sales_value"))
        bonni = next(
            it
            for it in result["line_items"]
            if "BONNISAN DROP" in (it.get("product_name") or "").upper()
        )
        self.assertIsNone(bonni["sales_value"])

    @unittest.skipUnless(
        os.path.isfile(r"C:\Users\adity\Downloads\shree hari oct 26 (1).pdf"),
        "live PDF not present",
    )
    def test_live_pdf_optional(self):
        from pathlib import Path

        from services.sales_statement_extractor import extract_sales_statement

        path = Path(r"C:\Users\adity\Downloads\shree hari oct 26 (1).pdf")
        result = extract_sales_statement(path.read_bytes(), path.name)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(
            extra.get("extraction_method"), "stock_statement_purchase_free_shortage"
        )
        self.assertGreaterEqual(len(result.get("line_items") or []), 40)
        self.assertEqual(result["totals"].get("sales_value"), 1700136.0)
        self.assertAlmostEqual(
            float(result["totals"].get("closing_value") or 0), 246757.61, places=2
        )
        bonni = next(
            it
            for it in result["line_items"]
            if "BONNISAN DROP" in (it.get("product_name") or "").upper()
        )
        self.assertEqual(bonni["sales_qty"], 60.0)
        self.assertIsNone(bonni["sales_value"])
        self.assertEqual(bonni["closing_value"], 10921.35)


if __name__ == "__main__":
    unittest.main()

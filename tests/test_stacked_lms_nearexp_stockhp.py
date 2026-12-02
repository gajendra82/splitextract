"""OPENING/PURCHASE/LMS/SALES/CLOSING/NEAREXP stacked STOCK STATEMENT pages.

LMS stays out of sales_qty; money is footer-only (qty-only lines).
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.stock_native_resolver import (
    _is_stacked_lms_nearexp_layout,
    items_from_stacked_lms_nearexp_text,
    parse_pdf_free_column_statement,
)

_SAMPLE = """
RAJESH MEDICOSE
KHARSIA [CG] 496661
STOCK STATEMENT : THE HIMALAYA DRUG COMPANY
01/10/2026-31/10/2026
PRODUCT
OPENING
PURCHASE
LMS
SALES
CLOSING
NEAREXP
Bonnisan Drops
30ml
40
-
60
40
-
-
Bonnisan Liq
100ml
108
-
60
40
68
-
Tentex Forte Tab.
10'S
46
600
110
483
163
2
Liv.52 Tab
60'S
-
-
-
-
-
-
 485560.73
1013842.60
 465492.46
""".strip()


class StackedLmsNearexpStockHpTests(unittest.TestCase):
    def test_chrome_detects_opening_purchase_lms_sales(self):
        self.assertTrue(_is_stacked_lms_nearexp_layout(_SAMPLE))

    def test_sales_qty_not_lms_and_footer_money(self):
        parsed = items_from_stacked_lms_nearexp_text(_SAMPLE)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed.get("qty_only"))
        self.assertEqual(parsed.get("sales_value"), 1013842.6)
        self.assertEqual(parsed.get("closing_value"), 465492.46)
        self.assertEqual(parsed.get("lms_value"), 485560.73)

        drops = next(
            it for it in parsed["line_items"] if "Bonnisan Drops" in it["product_name"]
        )
        self.assertEqual(drops["opening_qty"], 40.0)
        self.assertEqual(drops["receipts_qty"], 0.0)
        self.assertEqual(drops["lms"], 60.0)
        self.assertEqual(drops["sales_qty"], 40.0)
        self.assertEqual(drops["closing_qty"], 0.0)
        self.assertIsNone(drops["sales_value"])
        self.assertIsNone(drops["closing_value"])

        tentex = next(
            it for it in parsed["line_items"] if "Tentex Forte" in it["product_name"]
        )
        self.assertEqual(tentex["opening_qty"], 46.0)
        self.assertEqual(tentex["receipts_qty"], 600.0)
        self.assertEqual(tentex["lms"], 110.0)
        self.assertEqual(tentex["sales_qty"], 483.0)
        self.assertEqual(tentex["closing_qty"], 163.0)
        self.assertEqual(tentex["extra"]["near_expiry_qty"], 2.0)

    @unittest.skipUnless(
        os.path.isfile(r"C:\Users\adity\Downloads\StockHP (1).Pdf"),
        "live StockHP PDF not present",
    )
    def test_live_stockhp_pdf_optional(self):
        from services.sales_statement_extractor import extract_sales_statement

        path = Path(r"C:\Users\adity\Downloads\StockHP (1).Pdf")
        # Free-column entry (early stacked text).
        parsed = parse_pdf_free_column_statement(path.read_bytes(), path.name)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["totals"]["sales_value"], 1013842.6)

        # Full extract path must keep footer money and Sale≠LMS.
        result = extract_sales_statement(path.read_bytes(), path.name)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertTrue(extra.get("qty_only"))
        self.assertEqual(result["totals"]["sales_value"], 1013842.6)
        self.assertEqual(result["totals"]["closing_value"], 465492.46)
        self.assertEqual(extra.get("lms_value"), 485560.73)
        self.assertEqual(result.get("stockist_name"), "RAJESH MEDICOSE")
        self.assertIn("HIMALAYA", (result.get("company_name") or "").upper())
        self.assertEqual(result.get("period_from"), "2026-10-01")
        self.assertEqual(result.get("period_to"), "2026-10-31")

        drops = next(
            it
            for it in result["line_items"]
            if "Bonnisan Drops" in (it.get("product_name") or "")
        )
        self.assertEqual(drops["sales_qty"], 40.0)
        self.assertIsNone(drops["sales_value"])
        self.assertEqual(drops["extra"].get("lms_qty"), 60.0)

        tentex = next(
            it
            for it in result["line_items"]
            if "Tentex Forte" in (it.get("product_name") or "")
        )
        self.assertEqual(tentex["sales_qty"], 483.0)
        self.assertEqual(tentex["closing_qty"], 163.0)
        self.assertGreaterEqual(len(result["line_items"]), 50)


if __name__ == "__main__":
    unittest.main()

"""SSA ORIC qty-only: printed TOTAL / GRAND TOTAL + name/pack preservation.

Layout family: STOCK & SALES ANALYSIS ITEM|OPENING|RECEIPT|ISSUE|CLOSING
(qty-only). Prefer last GRAND TOTAL / stock TOTAL before PURCHASE DETAIL.
When printed totals disagree with line sums → TOTAL_MISMATCH; never map
ISSUE into sales_value; never invent product-name words.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _parse_ps_pharma_statement,
    _parse_statement_total_row,
    _ssa_oric_clean_product_fields,
)


GOEL_ORIC = """
GOEL MEDICAL AGENCIES
SHOP NO1, GROUND FLOOR, AMBEDKAR CHOWK, KKR
STOCK & SALES ANALYSIS (ZEAL (NEW)) 01-10-2026 - 31-10-2026
ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING
ZEAL (NEW)
ABANA TAB 60 TAB 38 0 5 33
AMALAKI TAB 60's 34 - 1 33
LIV.52 TAB 100 54 600 366 288
PILEX KIT (COMBO) 1Ps 30 0 - 30
ORO-T 100 ML 6 50 6 50
TENTEX FORTE 10 TAB 751 - 368 383
TOTAL 290651 350333 384707 263402
PURCHASE DETAIL :-
SUPPLIER NAME INVOICE NO. DATE RECEIVE DATE AMOUNT
HIMALAYA WELLNESS COM ZIRAKPUR 5256115959 01-10-2026 01-10-2026 65608.00
TOTAL : 419162.00
HIMALAYA WELLNESS ZIRAKPUR CDNB00008 20-08-2026 9368.00 9368.00 72
TOTAL : 13853.00
"""

GOEL_WITH_GRAND = """
STOCK & SALES ANALYSIS (ZEAL) 01-10-2026 - 31-10-2026
ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING
ABANA TAB 60 TAB 38 0 5 33
TOTAL 100 200 50 150
GRAND TOTAL 290651 350333 384707 263402
PURCHASE DETAIL :-
TOTAL : 419162.00
"""


class TestSsaOricPrintedTotals(unittest.TestCase):
    def test_prefers_stock_total_before_purchase_detail(self):
        parsed = _parse_statement_total_row(GOEL_ORIC)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["opening_qty"], 290651.0)
        self.assertEqual(parsed["receipts_qty"], 350333.0)
        self.assertEqual(parsed["sales_qty"], 384707.0)
        self.assertEqual(parsed["closing_qty"], 263402.0)
        self.assertEqual(
            parsed["total_row_format"], "opening_receipt_issue_closing"
        )

    def test_prefers_last_grand_total_over_section_total(self):
        parsed = _parse_statement_total_row(GOEL_WITH_GRAND)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["opening_qty"], 290651.0)
        self.assertIn("GRAND", str(parsed["total_row_raw"]).upper())

    def test_printed_totals_flag_mismatch_without_issue_to_sales_value(self):
        with patch.dict(
            os.environ,
            {
                "STOCK_ORIC_QTY_KEEP_PRINTED_TOTALS": "true",
                "STOCK_REJECT_IMPLAUSIBLE_FOOTER_QTY_TOTALS": "true",
            },
            clear=False,
        ):
            result = _parse_ps_pharma_statement(GOEL_ORIC, "goel.jpg")
        self.assertIsNotNone(result)
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(totals["opening_qty"], 290651.0)
        self.assertEqual(totals["receipts_qty"], 350333.0)
        self.assertEqual(totals["sales_qty"], 384707.0)
        self.assertEqual(totals["closing_qty"], 263402.0)
        self.assertIsNone(totals.get("sales_value"))
        self.assertIsNone(totals.get("closing_value"))
        self.assertTrue(extra.get("TOTAL_MISMATCH"))
        self.assertIn("TOTAL_MISMATCH", extra.get("flags") or [])
        self.assertEqual(extra.get("total_row_source"), "footer_total")
        self.assertIsNone(extra.get("oric_footer_qty_remapped"))
        self.assertFalse(bool(extra.get("has_printed_sales_value")))
        line_sums = extra.get("line_item_qty_sums") or {}
        self.assertGreater(float(line_sums.get("opening_qty") or 0), 0)
        self.assertNotEqual(
            float(line_sums.get("opening_qty") or 0),
            float(totals["opening_qty"]),
        )
        validation = extra.get("printed_total_validation") or {}
        self.assertTrue(validation.get("compared"))
        self.assertFalse(validation.get("ok"))


class TestSsaOricNamePackPreservation(unittest.TestCase):
    def test_preserves_bracketed_product_name_and_pack(self):
        result = _parse_ps_pharma_statement(GOEL_ORIC, "goel.jpg")
        by_name = {i["product_name"]: i for i in result["line_items"]}
        self.assertIn("PILEX KIT (COMBO)", by_name)
        pilex = by_name["PILEX KIT (COMBO)"]
        self.assertEqual(str(pilex.get("packing") or "").upper(), "1PS")
        self.assertEqual(pilex["opening_qty"], 30.0)
        self.assertEqual(pilex["closing_qty"], 30.0)

    def test_liv52_bare_pack_becomes_100_tab(self):
        result = _parse_ps_pharma_statement(GOEL_ORIC, "goel.jpg")
        liv = next(
            i
            for i in result["line_items"]
            if str(i.get("product_name") or "").upper().startswith("LIV.52 TAB")
        )
        self.assertEqual(liv["product_name"], "LIV.52 TAB")
        self.assertEqual(str(liv.get("packing") or "").upper(), "100 TAB")
        self.assertEqual(liv["opening_qty"], 54.0)
        self.assertEqual(liv["receipts_qty"], 600.0)
        self.assertEqual(liv["sales_qty"], 366.0)
        self.assertEqual(liv["closing_qty"], 288.0)

    def test_clean_fields_never_appends_invisible_words(self):
        item = {"product_name": "ORO-T", "packing": "100 ML"}
        _ssa_oric_clean_product_fields(item)
        self.assertEqual(item["product_name"], "ORO-T")
        self.assertEqual(item["packing"], "100 ML")

        kit = {"product_name": "PILEX KIT (COMBO)", "packing": "1Ps"}
        _ssa_oric_clean_product_fields(kit)
        self.assertEqual(kit["product_name"], "PILEX KIT (COMBO)")

        tentex = {"product_name": "TENTEX", "packing": None}
        _ssa_oric_clean_product_fields(tentex)
        self.assertEqual(tentex["product_name"], "TENTEX")
        self.assertNotEqual(
            str(tentex.get("product_name") or "").upper(), "TENTEX FORTE"
        )


if __name__ == "__main__":
    unittest.main()

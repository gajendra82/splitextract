"""Qty-only STOCK & SALES STATEMENT: PACKG, OPENING, PURCHASE, PREV. SALES."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _is_stock_sales_opstk_curstk_short_text,
    _is_stock_sales_packg_opening_prev_text,
    _parse_stock_sales_packg_opening_prev_statement,
    _peek_suggests_swil_receipt_value,
)


HEADER = """
Ramesh G Medicals-Kaveripattinam
STOCK & SALES STATEMENT for The Month of Sep - 2026
Slno PRODUCT NAME PACKG OPENING PURCCHASE SALES CLOSING EXPIRY PREV. SALES
"""

BODY = """
1 BONNISAN DROPS 30ML 65 0.00 6.00 59.00 1-2029 4.00
6 CYSTONE FORTE TAB 30 S 4 56.00 23.00 37.00 5-2028 36.00
11 EVECARE SYRUP 200ML 143 140.00 98.00 185.00 6-2028 185.00
Total : 0 0.00 69398.39 148108.35 107433.71
"""

SWIL_PEEK = (
    "Page No. 1 Sales & Stock Statement (From 01/08/2026 Upto 27/08/2026)\n"
    "PRODUCT NAME PACKING Op Qty Opening Bal Value Receipt Qty Receipt/Pur Value "
    "Issue Qty Issue/Sales Value Closing Qty Closing Bala Value Near Expiry\n"
)

SSA_PEEK = (
    "STOCK & SALES ANALYSIS 01-08-2026 - 31-08-2026\n"
    "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
)


class TestStockSalesPackgOpeningPrev(unittest.TestCase):
    def test_header_matches_qty_grid_only(self):
        self.assertTrue(_is_stock_sales_packg_opening_prev_text(HEADER))
        self.assertFalse(_is_stock_sales_packg_opening_prev_text(SWIL_PEEK))
        self.assertFalse(_is_stock_sales_packg_opening_prev_text(SSA_PEEK))
        self.assertFalse(_is_stock_sales_opstk_curstk_short_text(HEADER))
        self.assertTrue(_peek_suggests_swil_receipt_value(SWIL_PEEK))

    def test_evecare_keeps_printed_sales_qty(self):
        parsed = _parse_stock_sales_packg_opening_prev_statement(
            HEADER + BODY, "21947.pdf", "pdf"
        )
        self.assertIsNotNone(parsed)
        rows = {item["product_name"]: item for item in parsed["line_items"]}
        evecare = rows["EVECARE SYRUP"]
        self.assertEqual(evecare["opening_qty"], 143)
        self.assertEqual(evecare["receipts_qty"], 140)
        self.assertEqual(evecare["sales_qty"], 98)
        self.assertIsNone(evecare["sales_value"])
        self.assertEqual(evecare["closing_qty"], 185)
        self.assertIsNone(evecare["closing_value"])
        self.assertEqual(evecare["extra"]["last_month_sale"], 185)
        self.assertEqual(evecare["extra"]["field_source"]["sales_value"], "missing")
        self.assertEqual(evecare["packing"], "200ML")

        cystone = rows["CYSTONE FORTE TAB"]
        self.assertEqual(cystone["packing"], "30 S")
        self.assertEqual(cystone["opening_qty"], 4)
        self.assertEqual(cystone["receipts_qty"], 56)
        self.assertEqual(cystone["sales_qty"], 23)
        self.assertEqual(cystone["closing_qty"], 37)

        totals = parsed["totals"]
        self.assertEqual(totals["sales_value"], 69398.39)
        self.assertEqual(totals["closing_value"], 148108.35)
        self.assertEqual(totals["extra"]["last_month_sale_value"], 107433.71)
        self.assertEqual(totals["extra"]["opening_value"], 0)
        self.assertEqual(totals["extra"]["receipts_value"], 0)
        self.assertEqual(
            totals["extra"]["extraction_method"],
            "stock_sales_packg_opening_prev",
        )
        self.assertEqual(parsed["period_from"], "2026-09-01")
        self.assertEqual(parsed["period_to"], "2026-09-30")


if __name__ == "__main__":
    unittest.main()

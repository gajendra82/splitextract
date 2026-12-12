"""Marg SALE PURCHASES / PURCHASE SALES text PDF — qty columns from the two-row header.

The generic semantic table mapped TOTAL STOCK as purchase and left sales/closing
at 0. This layout already has an XLS parser; PDF/TXT dumps reuse it.
"""

from __future__ import annotations

import unittest

import fitz

from services.sales_statement_extractor import (
    _find_marg_sale_purchase_analysis_header,
    _is_ssa_opening_receipt_issue_value_text,
    _parse_marg_sale_purchase_analysis_text,
    extract_sales_statement,
)


HEADER = """\
ARAVALI WELLNESS PVT. LTD.
AMAR COMPLEX,KASAN ROAD,VPO.MANESAR,GURUGRAM-122051
STOCK & SALES ANALYSIS  (HIMALAYA ZEAL) 01/09/2026 - 23/09/2026  Reorder : Sale X 1.50
----------------------------------------------------------------------------------------------------------------------------------------
ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING   RE-
                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK   ORDER   AUG N/EXP
----------------------------------------------------------------------------------------------------------------------------------------
"""

ROWS = """\
AACTARIL SOAP 75GM                                61        0        0        0       61        0        0        0       61       -     0     0
ABANA TABLET 60'S                                 44        0        0        0       44        1        0        0       43       -     0     2
CLARINA CREAM 30GM                                24        0        2        0       26        0        0        0       26       -     0    26
HAIRZONE SOLUTION  60ML                           15        0        0        0       15        1        0        0       14       -     0     0
LIV 52 SYRUP 100ML                               273        0        0        0      273      253        0        0       20   359.5     0     0
"""

FOOTER = """\
----------------------------------------------------------------------------------------------------------------------------------------
Total Quantity                                  3093        0       10        0     3103      961        0        0     2142     618             0     0
Value in Rs.                                  381687        0     1047        0   382734   138206        0        0   259092   71000             0K
------------------------------------------------------------------------------------------------------------------------------------
LAST MONTH SALE        AUGUST
QUANTITY                    0
VALUE                    0.00
"""

STATEMENT = HEADER + ROWS + FOOTER

BUSY_SSA = """
SOME MEDICAL
STOCK & SALES ANALYSIS 01-08-2026 - 31-08-2026
ITEM DESCRIPTION          OPENING     PURCHASE      TOTAL       SALES      CLOSING
                           STOCK   QTY   FREE      STOCK    QTY  FREE      STOCK
ABANA TAB 60S                 10     0      0        10      2     0         8
"""

OPENING_RECEIPT = """
SOME MEDICAL
ITEM DESCRIPTION    OPENING    RECEIPT    ISSUE    CLOSING
ABANA TAB 60S           10         0        2         8
"""


def _pdf_bytes(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=842, height=595)
    y = 36
    for line in text.splitlines():
        page.insert_text((20, y), line, fontsize=7, fontname="cour")
        y += 11
    data = doc.tobytes()
    doc.close()
    return data


def _by_name(result):
    return {item["product_name"]: item for item in result["line_items"]}


class TestMargSalePurchaseAnalysisText(unittest.TestCase):
    def test_other_ssa_headers_are_not_claimed(self):
        self.assertIsNone(
            _parse_marg_sale_purchase_analysis_text(BUSY_SSA, "busy.pdf", "pdf")
        )
        self.assertIsNone(
            _parse_marg_sale_purchase_analysis_text(
                OPENING_RECEIPT, "ori.pdf", "pdf"
            )
        )
        self.assertFalse(_is_ssa_opening_receipt_issue_value_text(STATEMENT))

    def test_aug_nexp_child_columns_do_not_block_the_header(self):
        rows = [
            ["ITEM DESCRIPTION", "OPENING", "SALE", "REPL", "TOTAL", "PURCHASE", "REPL", "CLOSING", "RE"],
            ["", "STOCK", "PURCHASES", "RETURN", "OTHERS", "STOCK", "SALES", "RETURN", "OTHERS", "STOCK", "ORDER", "AUG", "N/EXP"],
        ]
        found = _find_marg_sale_purchase_analysis_header(rows)
        self.assertIsNotNone(found)
        _idx, roles = found
        self.assertEqual(roles["opening_qty"], 1)
        self.assertEqual(roles["sales_qty"], 6)
        self.assertEqual(roles["closing_qty"], 9)
        self.assertNotIn("aug", roles)

    def test_text_maps_sale_purchases_and_purchase_sales(self):
        parsed = _parse_marg_sale_purchase_analysis_text(
            STATEMENT, "aravali.pdf", "pdf"
        )
        self.assertIsNotNone(parsed)
        extra = (parsed.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "marg_sale_purchase_analysis")
        self.assertEqual(parsed["stockist_name"], "ARAVALI WELLNESS PVT. LTD.")
        self.assertIn("AMAR COMPLEX", parsed["stockist_address"] or "")
        self.assertEqual(parsed["company_name"], "HIMALAYA ZEAL")
        self.assertEqual(parsed["period_from"], "2026-09-01")
        self.assertEqual(parsed["period_to"], "2026-09-23")
        names = [item["product_name"] for item in parsed["line_items"]]
        self.assertEqual(
            names,
            [
                "AACTARIL SOAP",
                "ABANA TABLET",
                "CLARINA CREAM",
                "HAIRZONE SOLUTION",
                "LIV 52 SYRUP",
            ],
        )
        by_name = _by_name(parsed)
        aactaril = by_name["AACTARIL SOAP"]
        self.assertEqual(aactaril["packing"], "75GM")
        self.assertEqual(aactaril["opening_qty"], 61.0)
        self.assertEqual(aactaril["receipts_qty"], 0.0)
        self.assertEqual(aactaril["sales_qty"], 0.0)
        self.assertEqual(aactaril["closing_qty"], 61.0)
        self.assertIsNone(aactaril["sales_value"])
        self.assertIsNone(aactaril["closing_value"])
        abana = by_name["ABANA TABLET"]
        self.assertEqual(abana["packing"], "60'S")
        self.assertEqual(abana["opening_qty"], 44.0)
        self.assertEqual(abana["sales_qty"], 1.0)
        self.assertEqual(abana["closing_qty"], 43.0)
        clarina = by_name["CLARINA CREAM"]
        self.assertEqual(clarina["packing"], "30GM")
        self.assertEqual(clarina["sales_return_qty"], 2.0)
        self.assertEqual(clarina["subtotal_qty"], 26.0)
        self.assertEqual(clarina["closing_qty"], 26.0)
        hairzone = by_name["HAIRZONE SOLUTION"]
        self.assertEqual(hairzone["packing"], "60ML")
        self.assertEqual(hairzone["opening_qty"], 15.0)
        self.assertEqual(hairzone["sales_qty"], 1.0)
        self.assertEqual(hairzone["closing_qty"], 14.0)
        liv = by_name["LIV 52 SYRUP"]
        self.assertEqual(liv["packing"], "100ML")
        self.assertEqual(liv["opening_qty"], 273.0)
        self.assertEqual(liv["sales_qty"], 253.0)
        self.assertEqual(liv["closing_qty"], 20.0)
        self.assertEqual(liv["reorder_qty"], 359.5)
        self.assertEqual(parsed["totals"]["opening_qty"], 3093.0)
        self.assertEqual(parsed["totals"]["sales_qty"], 961.0)
        self.assertEqual(parsed["totals"]["closing_qty"], 2142.0)
        self.assertEqual(parsed["totals"]["sales_value"], 138206.0)
        self.assertEqual(parsed["totals"]["closing_value"], 259092.0)
        self.assertEqual(extra.get("opening_value"), 381687.0)
        self.assertEqual(extra.get("purchase_value"), 0.0)


class TestMargSalePurchaseAnalysisPdfExtract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(
            _pdf_bytes(STATEMENT), "aravali-zeal.pdf"
        )
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.by_name = _by_name(cls.result)

    def test_extract_uses_marg_parser_not_semantic_table(self):
        self.assertEqual(
            self.extra.get("extraction_method"), "marg_sale_purchase_analysis"
        )
        names = " | ".join(self.by_name).upper()
        self.assertNotIn("QUANTITY", names)
        self.assertNotIn("LAST MONTH", names)
        self.assertNotIn("VALUE", names)

    def test_printed_qtys_are_not_zeroed(self):
        abana = self.by_name["ABANA TABLET"]
        self.assertEqual(abana["packing"], "60'S")
        self.assertEqual(abana["opening_qty"], 44.0)
        self.assertEqual(abana["receipts_qty"], 0.0)
        self.assertEqual(abana["sales_qty"], 1.0)
        self.assertEqual(abana["closing_qty"], 43.0)
        liv = self.by_name["LIV 52 SYRUP"]
        self.assertEqual(liv["packing"], "100ML")
        self.assertEqual(liv["sales_qty"], 253.0)
        self.assertEqual(liv["closing_qty"], 20.0)
        self.assertIsNone(abana.get("sales_value"))
        self.assertIsNone(abana.get("closing_value"))
        self.assertEqual(self.result["totals"]["sales_value"], 138206.0)
        self.assertEqual(self.result["totals"]["closing_value"], 259092.0)


_RATE_HEADER = """\
STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS) 01-10-2026 - 31-10-2026
-------------------------------------------------------------------
ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING
                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK    RATE
-------------------------------------------------------------------
"""


class TestMargAnalysisTextRateHeader(unittest.TestCase):
    """Printed RATE child header feeds the existing rate column.

    A zero SALES column with movement in REPL./OTHERS stays in others_out.
    A printed Value in Rs. footer that disagrees with qty x rate is kept,
    and the line sales value is not cleared.
    """

    def _parse(self, body: str):
        return _parse_marg_sale_purchase_analysis_text(
            _RATE_HEADER + body, "rate-child.pdf", "pdf"
        )

    def test_rate_column_kept_and_others_out_stays_separate(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        0        0        4       11   100.00\n"
            "BONNISAN SYP                   200ML              6        0        0        0        6        3        0        1        2    50.00\n"
            "Total Quantity                                   16        5        0        0       21        3        0        5       13\n"
        )
        self.assertIsNotNone(parsed)
        items = parsed["line_items"]
        self.assertEqual([i["product_name"] for i in items], ["ABANA TAB", "BONNISAN SYP"])
        abana, bonnisan = items
        self.assertEqual(abana["opening_qty"], 10.0)
        self.assertEqual(abana["purchase_qty"], 5.0)
        self.assertEqual(abana["sales_qty"], 0.0)
        self.assertEqual(abana["others_out_qty"], 4.0)
        self.assertEqual(abana["closing_qty"], 11.0)
        self.assertEqual(abana["reorder_qty"], 0.0)
        self.assertEqual(abana["extra"]["rate"], 100.0)
        self.assertEqual(abana["extra"]["others_out_qty"], 4.0)
        self.assertEqual(abana["sales_value"], 0.0)
        self.assertEqual(abana["closing_value"], 1100.0)
        self.assertEqual(bonnisan["sales_qty"], 3.0)
        self.assertEqual(bonnisan["others_out_qty"], 1.0)
        self.assertEqual(bonnisan["sales_value"], 150.0)
        self.assertEqual(bonnisan["closing_qty"], 2.0)
        self.assertEqual(parsed["totals"]["sales_qty"], 3.0)
        extra = parsed["totals"]["extra"]
        self.assertNotIn("sales_from_others_out", extra)
        self.assertNotIn("line_values_dropped_vs_printed", extra)

    def test_printed_value_footer_disagreement_does_not_clear_line_sales(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        5        0        0       10   100.00\n"
            "  Quantity                                       10        5        0        0       15        5        0        0       10\n"
            "  Value in Rs.                                 1000      500        0        0     1500      400        0        0     1000\n"
        )
        item = parsed["line_items"][0]
        self.assertEqual(item["sales_qty"], 5.0)
        self.assertEqual(item["purchase_qty"], 5.0)
        self.assertEqual(item["opening_qty"], 10.0)
        self.assertEqual(item["closing_qty"], 10.0)
        self.assertEqual(item["others_out_qty"], 0.0)
        self.assertEqual(item["sales_value"], 500.0)
        self.assertEqual(item["closing_value"], 1000.0)
        self.assertEqual(parsed["totals"]["sales_qty"], 5.0)
        self.assertEqual(parsed["totals"]["sales_value"], 400.0)
        self.assertEqual(parsed["totals"]["closing_value"], 1000.0)
        self.assertNotIn(
            "line_values_dropped_vs_printed", parsed["totals"]["extra"]
        )


if __name__ == "__main__":
    unittest.main()

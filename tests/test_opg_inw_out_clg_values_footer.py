"""Opg/Inw/Out/Clg Values: footer — stacked Indian money must fill sales_value."""

from __future__ import annotations

import os
import unittest

from services.stock_native_resolver import extract_universal_stock_footer_financials
from services.sales_statement_extractor import (
    _is_opg_inw_out_clg_values_statement,
    _parse_opg_inw_out_clg_values_statement,
)

_STACKED_VALUES = """
BENGAL DRUG HOUSE
Bilaspur
Stock and Sales Statement of HIMALAYA DRUG- ZANDRA for 01-10-2026 to 31-10-2026
Item Name
Opg Qty
Inw Qty
Out Qty
Clg Qty
1
ARJUNA TAB, 60'S
41
-
14
27
2
BONNISAN DROPS, 30ML
32
-
23
9
3
BONNISON SYP, 200ML
32
-
6
26
4
CONFIDO TAB, 60'S
49
-
9
40
Values: HIMALAYA DRUG- ZANDRA
4,99,891
71,451
2,19,763
3,73,322
Values
4,99,891
71,451
2,19,763
3,73,322
Notes
Opg Qty and Clg Qty at Last Purchase Rate
Inw Qty and Out Qty at Actual Value
""".strip()

_SAME_LINE_VALUES = """
Stock and Sales Statement of ACME for 01-09-2026 to 30-09-2026
Item Name Opg Qty Inw Qty Out Qty Clg Qty
1 FOO TAB, 10S
10
0
2
8
2 BAR SYP, 100ML
5
1
3
3
3 BAZ CAP, 30S
20
0
5
15
Values: ACME
2,50,813 1,23,571 1,54,994 2,32,294
""".strip()


class OpgInwOutClgValuesFooterTests(unittest.TestCase):
    def test_stacked_values_footer_extract(self):
        footer = extract_universal_stock_footer_financials(_STACKED_VALUES)
        self.assertEqual(footer.get("source"), "values_four_money_band")
        self.assertEqual(footer.get("opening_value"), 499891.0)
        self.assertEqual(footer.get("inward_value"), 71451.0)
        self.assertEqual(footer.get("sales_value"), 219763.0)
        self.assertEqual(footer.get("closing_value"), 373322.0)

    def test_same_line_values_footer_still_works(self):
        footer = extract_universal_stock_footer_financials(_SAME_LINE_VALUES)
        self.assertEqual(footer.get("source"), "values_four_money_band")
        self.assertEqual(footer.get("sales_value"), 154994.0)
        self.assertEqual(footer.get("closing_value"), 232294.0)

    def test_value_analysis_title_not_values_four_band(self):
        """Stock And Value Analysis title must not steal line closing values."""
        blob = (
            "MEDICINE TRADERS\n"
            "Value Analysis\n"
            "1077.34\n"
            "1519.65\n"
            "7822.98\n"
            "2723.28\n"
            "OPENING VAILUE 40657.95\n"
            "PUR. +SR VALUE 134988.74\n"
            "SALE+ PR VALUE 125917.18\n"
        )
        footer = extract_universal_stock_footer_financials(blob)
        self.assertNotEqual(footer.get("source"), "values_four_money_band")
        self.assertEqual(footer.get("opening_value"), 40657.95)
        self.assertEqual(footer.get("sales_value"), 125917.18)
        self.assertEqual(footer.get("receipts_value"), 134988.74)

    def test_parser_fills_aggregate_sales_value(self):
        self.assertTrue(_is_opg_inw_out_clg_values_statement(_STACKED_VALUES))

        class _Page:
            def __init__(self, text: str) -> None:
                self._text = text

            def get_text(self, *_a, **_k) -> str:
                return self._text

        class _Doc:
            def __iter__(self):
                return iter([_Page(_STACKED_VALUES)])

        result = _parse_opg_inw_out_clg_values_statement(_Doc(), "zandra.pdf")
        self.assertIsNotNone(result)
        assert result is not None
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "opg_inw_out_clg_values_pdf")
        self.assertEqual(extra.get("layout"), "opg_inw_out_clg_values")
        self.assertEqual(result["totals"]["sales_value"], 219763.0)
        self.assertEqual(result["totals"]["closing_value"], 373322.0)
        self.assertEqual(result["totals"]["opening_value"], 499891.0)
        self.assertEqual(extra.get("inward_value"), 71451.0)
        self.assertTrue(extra.get("has_printed_sales_value"))
        # Line rows stay qty-only (no inventing per-SKU money).
        bonni = next(
            it for it in result["line_items"] if "BONNISAN" in it["product_name"]
        )
        self.assertEqual(bonni["sales_qty"], 23.0)
        self.assertIsNone(bonni["sales_value"])

    @unittest.skipUnless(
        os.path.isfile(
            r"C:\Users\adity\Downloads\Gmail - Fwd_ Stock and Sales Statement of HIMALAYA DRUG- ZANDRA for 01-10-2026 to 31-10-2026.PDF"
        ),
        "live PDF not present",
    )
    def test_live_pdf_optional(self):
        import fitz

        path = (
            r"C:\Users\adity\Downloads\Gmail - Fwd_ Stock and Sales Statement of "
            r"HIMALAYA DRUG- ZANDRA for 01-10-2026 to 31-10-2026.PDF"
        )
        doc = fitz.open(path)
        try:
            result = _parse_opg_inw_out_clg_values_statement(doc, os.path.basename(path))
        finally:
            doc.close()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["totals"]["sales_value"], 219763.0)
        self.assertEqual(result["totals"]["closing_value"], 373322.0)


if __name__ == "__main__":
    unittest.main()

"""Labeled stock-value footer regex must compile and parse printed money.

Layout family: footer lines like Opening/Purchase/Sales/Closing stock value.
"""

from __future__ import annotations

import re
import unittest

from services.sales_statement_extractor import (
    _apply_labeled_stock_value_footer,
    _parse_labeled_stock_value_footer,
)


class TestLabeledStockValueFooter(unittest.TestCase):
    def test_sales_value_lookbehind_compiles(self):
        """Regression: variable-width (?<!last\\s+month\\s) crashed re.compile."""
        pat = (
            r"(?<!previous\s)(?<!last\smonth\s)sales\s+value"
            r"\s*(?:[:\-–—]\s*)*([0-9][0-9,]*(?:\.\d+)?)"
        )
        re.compile(pat, re.I)

    def test_parse_labeled_footer_values(self):
        blob = (
            "Opening stock value: 1,234.50\n"
            "Purchase value 500.00\n"
            "Sales value: 10033.23\n"
            "Closing stock value - 888.10\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found["opening_value"], 1234.50)
        self.assertEqual(found["purchase_value"], 500.00)
        self.assertEqual(found["sales_value"], 10033.23)
        self.assertEqual(found["closing_value"], 888.10)

    def test_skips_previous_and_last_month_sales_value(self):
        blob = (
            "Previous sales value: 99.00\n"
            "Last month sales value: 88.00\n"
            "Sales value: 77.00\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found.get("sales_value"), 77.00)

    def test_apply_fills_null_totals(self):
        result = {"totals": {"sales_value": None, "closing_value": None, "extra": {}}}
        out = _apply_labeled_stock_value_footer(
            result,
            "Sales value: 10033.23\nClosing stock value: 500.5",
        )
        self.assertEqual(out["totals"]["sales_value"], 10033.23)
        self.assertEqual(out["totals"]["closing_value"], 500.5)
        self.assertEqual(
            out["totals"]["extra"].get("total_row_source"),
            "labeled_stock_value_footer",
        )

    def test_opstk_curstk_double_colon_sales_value(self):
        """Stock & Sales Report footers: Sales Value:: / Opg.Stk Val / Cl.Stk Val."""
        blob = (
            "Opg.Stk Val: 390961.60 Purc.Value: : 0.00 Sales Value:: 297121.61\n"
            "Cl.Stk Val: 33802.20 Pur.RetVal :: 0.00 SalRet Val: : 0.00\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found.get("opening_value"), 390961.60)
        self.assertEqual(found.get("purchase_value"), 0.00)
        self.assertEqual(found.get("sales_value"), 297121.61)
        self.assertEqual(found.get("closing_value"), 33802.20)

    def test_sales_value_double_colon_alone(self):
        self.assertEqual(
            _parse_labeled_stock_value_footer("Sales Value:: 297121.61").get(
                "sales_value"
            ),
            297121.61,
        )

    def test_gemini_footer_text_peel_via_apply(self):
        result = {
            "totals": {
                "sales_value": None,
                "closing_value": None,
                "extra": {
                    "opening_value": "390961.60",
                    "purchase_value": "0.00",
                    "footer_text": (
                        "Opg.Stk Val: 390961.60 Purc.Value: : 0.00 "
                        "Sales Value:: 297121.61\n"
                        "Cl.Stk Val: 33802.20"
                    ),
                },
            }
        }
        out = _apply_labeled_stock_value_footer(
            result, result["totals"]["extra"]["footer_text"]
        )
        self.assertEqual(out["totals"]["sales_value"], 297121.61)
        self.assertEqual(out["totals"]["closing_value"], 33802.20)

    def test_op_stock_value_cl_stock_value_and_leading_dot(self):
        """Stock And Sale Report(Month) footer: Op/Cl Stock Value + Purchase .00."""
        blob = (
            "Op Stock Value 472114.42\n"
            "Purchase Value .00\n"
            "Sales Value 190986.65\n"
            "Cl Stock Value 266111.61\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found.get("opening_value"), 472114.42)
        self.assertEqual(found.get("purchase_value"), 0.0)
        self.assertEqual(found.get("sales_value"), 190986.65)
        self.assertEqual(found.get("closing_value"), 266111.61)

    def test_stock_and_value_analysis_psr_spr_vailue_footer(self):
        """OPENING VAILUE / PUR.+SR VALUE / SALE+PR VALUE printed footers."""
        blob = (
            "OPENING VAILUE 40657.95\n"
            "PUR. +SR VALUE 134988.74\n"
            "SALE+ PR VALUE 125917.18\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found.get("opening_value"), 40657.95)
        self.assertEqual(found.get("purchase_value"), 134988.74)
        self.assertEqual(found.get("sales_value"), 125917.18)

    def test_psr_spr_value_ocr_split_val_ue(self):
        """Words path may split VALUE → VAL UE on PUR.+SR / SALE+PR footers."""
        blob = (
            "PUR. +SR VAL UE 134988.74\n"
            "SALE+ PR VAL UE 125917.18\n"
        )
        found = _parse_labeled_stock_value_footer(blob)
        self.assertEqual(found.get("purchase_value"), 134988.74)
        self.assertEqual(found.get("sales_value"), 125917.18)


if __name__ == "__main__":
    unittest.main()

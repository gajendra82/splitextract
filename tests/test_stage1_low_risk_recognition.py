"""Stage 1 header, decimal, and label recognition. No Gemini calls."""

from __future__ import annotations

import unittest

from services.extraction_quality import _score_financial_extraction
from services.sales_statement_extractor import _parse_ps_pharma_statement
from services.stock_header_resolver import resolve_columns
from services.stock_native_resolver import (
    _expand_glued_numbers,
    _footer_label_to_key,
    _is_labeled_value_footer_name,
)
from services.stock_native_tables import (
    _join_split_decimal_tokens,
    _split_glued_header_text,
)


def _cells(*texts):
    return [
        {"text": text, "x_center": None, "col_index": i, "subheader_text": None}
        for i, text in enumerate(texts)
    ]


def _by_header(result):
    return {col["header_text"]: col for col in result["columns"]}


class ClosingAsOnHeaderTests(unittest.TestCase):
    def test_total_stock_is_closing_when_no_movement_columns(self):
        result = resolve_columns(
            _cells("S.No", "Description", "Total Stock", "Unit")
        )
        mapped = _by_header(result)
        self.assertEqual(mapped["Total Stock"]["canonical"], "closing_qty")
        self.assertEqual(mapped["Total Stock"]["reason"], "closing_as_on_total_stock")

    def test_total_stock_stays_put_when_sales_is_present(self):
        result = resolve_columns(
            _cells("Product", "Opening", "Receipt", "Sales", "Total Stock", "Closing")
        )
        reasons = {col["reason"] for col in result["columns"]}
        self.assertNotIn("closing_as_on_total_stock", reasons)
        mapped = _by_header(result)
        self.assertNotEqual(mapped["Sales"]["canonical"], "closing_qty")


class SsaUeClosingDumpHeaderTests(unittest.TestCase):
    def test_scrolled_ue_value_closing_dump_is_remapped(self):
        result = resolve_columns(
            _cells("ITEM", "UE", "VALUE", "CLOSING", "QTY", "VALUE", "DUMP", "QTY")
        )
        canons = [col["canonical"] for col in result["columns"]]
        self.assertIn("sales_value", canons)
        self.assertIn("closing_qty", canons)
        self.assertIn("closing_value", canons)
        self.assertIn("dump_qty", canons)
        self.assertTrue(
            any(col["reason"] == "ssa_ue_value_closing_dump" for col in result["columns"])
        )

    def test_full_oric_parents_are_not_remapped(self):
        result = resolve_columns(
            _cells(
                "ITEM",
                "OPENING",
                "RECEIPT",
                "ISSUE",
                "CLOSING",
                "DUMP",
            )
        )
        reasons = {col["reason"] for col in result["columns"]}
        self.assertNotIn("ssa_ue_value_closing_dump", reasons)
        mapped = _by_header(result)
        self.assertEqual(mapped["OPENING"]["canonical"], "opening_qty")

    def test_cl_qty_headers_are_not_treated_as_total_stock(self):
        result = resolve_columns(
            _cells("Product", "Op", "Sale", "Sa Val", "Cl Qty", "Cl Val")
        )
        reasons = {col["reason"] for col in result["columns"]}
        self.assertNotIn("closing_as_on_total_stock", reasons)
        self.assertNotIn("ssa_ue_value_closing_dump", reasons)
        mapped = _by_header(result)
        self.assertEqual(mapped["Sale"]["canonical"], "sales_qty")


class SplitDecimalGeometryTests(unittest.TestCase):
    def test_close_fraction_is_joined(self):
        joined = _join_split_decimal_tokens(
            [
                {"text": "9322.", "x0": 100, "x1": 130},
                {"text": "38", "x0": 132, "x1": 148},
            ]
        )
        self.assertEqual([tok["text"] for tok in joined], ["9322.38"])

    def test_far_fraction_stays_split(self):
        joined = _join_split_decimal_tokens(
            [
                {"text": "9322.", "x0": 100, "x1": 130},
                {"text": "38", "x0": 200, "x1": 220},
            ]
        )
        self.assertEqual([tok["text"] for tok in joined], ["9322.", "38"])

    def test_three_digit_neighbour_is_not_a_fraction(self):
        joined = _join_split_decimal_tokens(
            [
                {"text": "10.", "x0": 10, "x1": 20},
                {"text": "250", "x0": 21, "x1": 40},
            ]
        )
        self.assertEqual([tok["text"] for tok in joined], ["10.", "250"])

    def test_existing_decimal_token_is_unchanged(self):
        joined = _join_split_decimal_tokens(
            [{"text": "9322.38", "x0": 100, "x1": 150}]
        )
        self.assertEqual(joined[0]["text"], "9322.38")

    def test_missing_position_does_not_join(self):
        joined = _join_split_decimal_tokens(
            [{"text": "9322."}, {"text": "38"}]
        )
        self.assertEqual([tok["text"] for tok in joined], ["9322.", "38"])

    def test_expand_path_uses_the_same_gap(self):
        expanded = _expand_glued_numbers(
            [
                {"text": "9322.", "x0": 10, "x1": 40},
                {"text": "38", "x0": 42, "x1": 55},
            ]
        )
        self.assertEqual(expanded[0]["text"], "9322.38")


class SmallRecognitionTests(unittest.TestCase):
    def test_zeus_division_is_a_company_name(self):
        text = """
M/S SAMPLE AGENCY
STOCK & SALES ANALYSIS (ZEUS) 01-09-2026 - 29-09-2026
ITEM DESCRIPTION                 OPENING   RECEIPT     ISSUE   CLOSING
ASHVAGANDHA CAP        60'S         12         -         4         8
"""
        parsed = _parse_ps_pharma_statement(text, "zeus.pdf")
        self.assertEqual(parsed["company_name"], "HIMALAYA ZEUS")

    def test_tb_pack_stays_packing(self):
        text = """
M/S SAMPLE AGENCY
STOCK & SALES ANALYSIS (ZEAL) 01-09-2026 - 29-09-2026
ITEM DESCRIPTION                 OPENING   RECEIPT     ISSUE   CLOSING
BONNISAN DROPS         100TB        12         -         4         8
"""
        parsed = _parse_ps_pharma_statement(text, "tb.pdf")
        row = parsed["line_items"][0]
        self.assertIn("100TB", str(row.get("packing") or "").upper().replace(" ", ""))
        self.assertEqual(row["opening_qty"], 12.0)
        self.assertEqual(row["sales_qty"], 4.0)

    def test_footer_spellings_map_without_dropping_prate(self):
        self.assertTrue(_is_labeled_value_footer_name("opening vailue"))
        self.assertEqual(_footer_label_to_key("opening vailue"), "opening_value")
        self.assertEqual(_footer_label_to_key("pur + sr value"), "receipts_value")
        self.assertEqual(_footer_label_to_key("sale + pr value"), "sales_value")
        self.assertEqual(
            _footer_label_to_key("sales value on prate"), "sales_value"
        )
        self.assertTrue(_is_labeled_value_footer_name("opening value"))

    def test_whole_words_are_not_split_and_known_glues_still_are(self):
        self.assertIsNone(_split_glued_header_text("VALUE"))
        self.assertIsNone(_split_glued_header_text("QTY"))
        self.assertEqual(_split_glued_header_text("QtyLM"), ("Qty", "LM"))
        self.assertEqual(_split_glued_header_text("FreeSales"), ("Free", "Sales"))

    def test_footer_dict_authoritative_flag_avoids_the_mismatch_cap(self):
        extra = {
            "footer_detected_columns": ["sales_value", "closing_value"],
            "footer_financials": {"printed_values_authoritative": True},
            "financial_validation": {
                "is_valid": False,
                "mismatch_count": 2,
                "printed_footer_complete": True,
            },
        }
        result = {"totals": {"sales_value": 10.0, "closing_value": 20.0}}
        scored = _score_financial_extraction(result, extra)
        self.assertGreater(scored["score"], 40)
        bare = dict(extra)
        bare["footer_financials"] = {}
        capped = _score_financial_extraction(result, bare)
        self.assertLessEqual(capped["score"], 40)


if __name__ == "__main__":
    unittest.main()

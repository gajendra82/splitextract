"""MetaLinks OP / <---Receipts---> / Sales / Closing TXT (no printed STOCK word)."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from services.sales_statement_extractor import (
    _is_op_receipts_sales_closing_chrome,
    _match_text_stock_family,
    _parse_text_stock_fallback,
    extract_sales_statement,
)


SAMPLE = """
\x1bM


between 9/1/2026 and 9/30/2026                                                   Page - 1
------------------------------------------------------------------------------------------------
Product Name               Packing       OP <---Receipts--->  <----Sales---->  <---Closing---->
                                        Qty    Qty     Value    Qty     Value    Qty      Value
------------------------------------------------------------------------------------------------
EVECARE FORTE 3X10-TANLET  3X10           0     84   5446.56     84   5446.56      0       0.00
RENOSANTE 60-CAPSULES      60            25      0      0.00      1    324.21     24    7781.04
GASEX 100-TABLETS          100 S         35      0      0.00     15   2087.10     20    2782.80
-------------------------------------------------------------------------- Follow page ... 2
between 9/1/2026 and 9/30/2026                                                   Page - 2
------------------------------------------------------------------------------------------------
Product Name               Packing       OP <---Receipts--->  <----Sales---->  <---Closing---->
                                        Qty    Qty     Value    Qty     Value    Qty      Value
------------------------------------------------------------------------------------------------
PILEX FORTE 30-TABLETS     30            15      0      0.00     15   1584.15      0       0.00
------------------------------------------------------------------------------------------------
                                  396950.98         81976.83        245474.19         233453.62
------------------------------------------------------------------------------------------------
Powered by MetaLinks                                                                                     End.
\x1bP
"""

_LIVE = Path(
    r"C:\Users\Prerana Bhalerao\Downloads\DOC-20261001-WA0018.txt"
)


class TestOpReceiptsSalesClosingTxt(unittest.TestCase):
    def test_chrome_and_family_match_without_stock_word(self):
        self.assertTrue(_is_op_receipts_sales_closing_chrome(SAMPLE))
        matched = _match_text_stock_family(SAMPLE)
        self.assertIsNotNone(matched)
        family, roles, _has_code = matched
        self.assertEqual(family, "op_receipts_sales_closing")
        self.assertIn("sales_qty", roles)
        self.assertIn("sales_value", roles)

    def test_kill_switch_rejects_family(self):
        with patch(
            "services.sales_statement_extractor._txt_op_receipts_sales_closing_enabled",
            return_value=False,
        ):
            self.assertIsNone(_match_text_stock_family(SAMPLE))

    def test_parse_rows_period_and_value_footer(self):
        parsed = _parse_text_stock_fallback(SAMPLE, "metalinks.txt")
        self.assertIsNotNone(parsed)
        extra = parsed["totals"]["extra"]
        self.assertEqual(extra.get("txt_family"), "op_receipts_sales_closing")
        self.assertEqual(extra.get("extraction_method"), "txt_stock_fallback")
        self.assertEqual(extra.get("total_row_source"), "op_receipts_value_footer")
        self.assertEqual(parsed.get("period_from"), "2026-09-01")
        self.assertEqual(parsed.get("period_to"), "2026-09-30")
        self.assertIsNone(parsed.get("stockist_name"))
        self.assertEqual(parsed["totals"].get("sales_value"), 245474.19)
        self.assertEqual(parsed["totals"].get("closing_value"), 233453.62)
        self.assertEqual(extra.get("opening_value"), 396950.98)
        self.assertEqual(extra.get("receipts_value"), 81976.83)

        by_name = {i["product_name"]: i for i in parsed["line_items"]}
        self.assertEqual(len(parsed["line_items"]), 4)
        eve = by_name["EVECARE FORTE 3X10-TANLET"]
        self.assertEqual(eve["packing"], "3X10")
        self.assertEqual(eve["opening_qty"], 0.0)
        self.assertEqual(eve["receipts_qty"], 84.0)
        self.assertEqual(eve["sales_qty"], 84.0)
        self.assertEqual(eve["closing_qty"], 0.0)
        self.assertEqual(eve["sales_value"], 5446.56)
        reno = by_name["RENOSANTE 60-CAPSULES"]
        self.assertEqual(reno["opening_qty"], 25.0)
        self.assertEqual(reno["sales_qty"], 1.0)
        self.assertEqual(reno["closing_qty"], 24.0)
        self.assertEqual(reno["closing_value"], 7781.04)

    def test_extract_sales_statement_end_to_end(self):
        result = extract_sales_statement(SAMPLE.encode("utf-8"), "metalinks.txt")
        extra = result["totals"]["extra"]
        self.assertEqual(extra.get("txt_family"), "op_receipts_sales_closing")
        self.assertEqual(len(result["line_items"]), 4)
        self.assertEqual(result.get("period_from"), "2026-09-01")
        self.assertEqual(result.get("period_to"), "2026-09-30")

    @unittest.skipUnless(_LIVE.is_file(), "live MetaLinks TXT absent")
    def test_live_wa0018_txt(self):
        result = extract_sales_statement(_LIVE.read_bytes(), _LIVE.name)
        extra = result["totals"]["extra"]
        self.assertEqual(extra.get("txt_family"), "op_receipts_sales_closing")
        self.assertGreaterEqual(len(result["line_items"]), 50)
        self.assertEqual(result.get("period_from"), "2026-09-01")
        self.assertEqual(result.get("period_to"), "2026-09-30")
        self.assertEqual(result["totals"].get("sales_value"), 245474.19)
        self.assertEqual(result["totals"].get("closing_value"), 233453.62)
        names = {i["product_name"] for i in result["line_items"]}
        self.assertIn("EVECARE FORTE 3X10-TANLET", names)
        self.assertIn("TENTEX FORTE 10-TABLETS", names)
        self.assertNotIn("Powered by MetaLinks", names)


if __name__ == "__main__":
    unittest.main()

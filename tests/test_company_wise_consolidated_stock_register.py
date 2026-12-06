"""Tests for COMPANY WISE CONSOLIDATED STOCK REGISTER PDF parser."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _is_company_wise_consolidated_stock_register_text,
    _parse_company_wise_consolidated_stock_register,
    _swil_land_group_words,
)


SAMPLE_HEADER = """
M/S MAA TARA DISTRIBUTORS
DISTRIBUTION
COMPANY WISE CONSOLIDATED STOCK REGISTER Page : 1
From : 01-09-2026 [Tuesday] To : 30-09-2026 [Wednesday]
ITEM NAME OPENING RECEIPT ISSUE CLOSING PURC. VALUE
QUANTITY QUANTITY QUANTITY QUANTITY Rs.p. Rs.p.
"""


class _FakePage:
    def __init__(self, text: str, words: list) -> None:
        self._text = text
        self._words = words

    def get_text(self, mode: str = "text"):
        if mode == "words":
            return list(self._words)
        return self._text


class _FakeDoc:
    def __init__(self, pages: list) -> None:
        self._pages = pages

    def __iter__(self):
        return iter(self._pages)


class TestCompanyWiseConsolidatedStockRegister(unittest.TestCase):
    def test_detection_matches_only_this_format(self):
        self.assertTrue(_is_company_wise_consolidated_stock_register_text(SAMPLE_HEADER))
        self.assertFalse(
            _is_company_wise_consolidated_stock_register_text(
                "STOCK REGISTER - SUMMARY\nITEM NAME O.B. PUR. S.RTN SALE P.RTN C.B."
            )
        )
        self.assertFalse(_is_company_wise_consolidated_stock_register_text(""))

    def test_parses_quantities_rate_sales_value_and_company_totals(self):
        words_p1 = [
            (42.8, 73.5, 72.0, 82.0, "│ITEM"),
            (78.0, 73.5, 98.0, 82.0, "NAME"),
            (172.5, 73.5, 217.7, 82.0, "│OPENING"),
            (228.0, 73.5, 272.5, 82.0, "│RECEIPT"),
            (282.8, 73.5, 317.5, 82.0, "│ISSUE"),
            (337.5, 73.5, 382.7, 82.0, "│CLOSING"),
            (393.0, 73.5, 427.7, 82.0, "│PURC."),
            (462.8, 73.5, 487.7, 82.0, "VALUE"),
            (48.0, 115.0, 86.7, 123.0, "HIMALAYA"),
            (93.0, 115.0, 150.0, 123.0, "(ZEAL)"),
            (48.0, 146.0, 82.7, 154.0, "GASEX"),
            (87.8, 146.0, 120.0, 154.0, "TAB."),
            (124.0, 146.0, 145.0, 154.0, "100S"),
            (198.0, 146.0, 222.2, 154.0, "2.00"),
            (258.0, 146.0, 277.7, 154.0, "100.00"),
            (312.8, 146.0, 332.5, 154.0, "12.00"),
            (363.0, 146.0, 387.2, 154.0, "90.00"),
            (402.8, 146.0, 432.2, 154.0, "139.14"),
            (457.5, 146.0, 492.2, 154.0, "12522.60"),
            (48.0, 200.0, 82.7, 208.0, "COMPANY"),
            (87.8, 200.0, 117.2, 208.0, "TOTAL:"),
            (183.0, 200.0, 222.2, 208.0, "278.28"),
            (237.8, 200.0, 277.7, 208.0, "13914.00"),
            (292.5, 200.0, 332.5, 208.0, "1669.68"),
            (348.0, 200.0, 387.2, 208.0, "12522.60"),
            (453.0, 200.0, 492.2, 208.0, "12522.60"),
        ]
        doc = _FakeDoc([_FakePage(SAMPLE_HEADER, words_p1)])
        res = _parse_company_wise_consolidated_stock_register(doc, "sample.pdf")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["stockist_name"], "M/S MAA TARA DISTRIBUTORS")
        self.assertEqual(res["company_name"], "HIMALAYA")
        self.assertEqual(res["period_from"], "2026-09-01")
        self.assertEqual(res["period_to"], "2026-09-30")
        self.assertEqual(len(res["line_items"]), 1)
        item = res["line_items"][0]
        self.assertEqual(item["product_name"], "GASEX TAB. 100S")
        self.assertEqual(item["opening_qty"], 2.0)
        self.assertEqual(item["receipts_qty"], 100.0)
        self.assertEqual(item["sales_qty"], 12.0)
        self.assertEqual(item["sales_value"], 1669.68)
        self.assertEqual(item["closing_qty"], 90.0)
        self.assertEqual(item["closing_value"], 12522.6)
        self.assertEqual(item["extra"]["rate"], 139.14)
        self.assertEqual(res["totals"]["sales_value"], 1669.68)
        self.assertEqual(res["totals"]["closing_value"], 12522.6)


if __name__ == "__main__":
    unittest.main()

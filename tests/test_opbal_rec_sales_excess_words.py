"""OPBAL|REC|SALES TOTAL|STOCK EXCESS words path (LST MN/FOR MN are history)."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _apply_opbal_value_in_thousands_footer,
    _assign_opbal_rec_sales_excess_row,
    _is_opbal_rec_sales_excess_text,
    _looks_like_zandra_stock_sale_text,
    _opbal_rec_sales_excess_header_centres,
    _opbal_sales_stock_choose_sales_closing,
    _parse_opbal_rec_sales_excess_ocr_line,
    _parse_opbal_rec_sales_excess_ocr_text,
    _parse_opbal_rec_sales_excess_words_pages,
    _parse_opbal_value_in_thousands_footer,
)


def _w(x0: float, y0: float, text: str, width: float = 20.0):
    return (x0, y0, x0 + width, y0 + 8.0, text, 0, 0, 0)


SAU_TEXT = """
STOCK & SALES STATEMENT          SAU PHARMA PVT LTD          Page 1/2
For the month Sep 2026                                    30/09/2026
PRODUCT NAME     PACKING   OPBAL  REC.        S A L E S              S T O C K
                                  AVG.  LST MN  FOR MN  TOTAL  EXCESS  Nr. EXP.
HIMALAYA ZANDRA
ARJUNA TAB       60TAB       0     0     2      0       0       0
CYSTONE SYRUP    200ML       2     0     8      6       2       0
EVECARE SYP      200 ML     27     0     1      1       6      21      19
SEPTILIN TAB     60S        55     0    23     21      45      10
"""


class TestOpbalRecSalesExcessDetector(unittest.TestCase):
    def test_sau_layout_matches(self):
        self.assertTrue(_is_opbal_rec_sales_excess_text(SAU_TEXT))

    def test_zandra_does_not_steal_despite_zandra_banner(self):
        self.assertFalse(_looks_like_zandra_stock_sale_text(SAU_TEXT))

    def test_classic_opbal_issue_closing_not_claimed(self):
        classic = """
STOCK & SALES STATEMENT
PRODUCT NAME PACKING Op.Bal Receipt Total Issue Closing Dump
ITEM 60TAB 1 0 1 0 1 0
"""
        self.assertFalse(_is_opbal_rec_sales_excess_text(classic))


class TestOpbalRecSalesExcessAssign(unittest.TestCase):
    def setUp(self):
        header_rows = [
            [
                _w(12, 55, "PRODUCT"),
                _w(59, 55, "NAME"),
                _w(177, 55, "PACKING"),
                _w(235, 55, "OPBAL"),
                _w(286, 55, "REC."),
                _w(348, 55, "S"),
                _w(475, 55, "S"),
            ],
            [
                _w(328, 67, "AVG."),
                _w(359, 67, "LST"),
                _w(377, 67, "MN"),
                _w(401, 67, "FOR"),
                _w(423, 67, "MN"),
                _w(449, 67, "TOTAL"),
                _w(484, 67, "EXCESS"),
                _w(527, 67, "Nr."),
                _w(542, 67, "EXP."),
            ],
        ]
        self.centres = _opbal_rec_sales_excess_header_centres(header_rows)
        self.assertIsNotNone(self.centres)

    def test_total_is_sales_excess_is_closing(self):
        row = [
            _w(12, 100, "CYSTONE"),
            _w(58, 100, "SYRUP"),
            _w(177, 100, "200ML"),
            _w(260, 100, "2"),
            _w(302, 100, "0"),
            _w(344, 100, "8"),
            _w(386, 100, "6"),
            _w(431, 100, "2"),
            _w(473, 100, "0"),
        ]
        item = _assign_opbal_rec_sales_excess_row(row, self.centres)
        self.assertEqual(item["product_name"], "CYSTONE SYRUP")
        self.assertEqual(item["packing"], "200ML")
        self.assertEqual(item["opening_qty"], 2.0)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["sales_qty"], 2.0)
        self.assertEqual(item["closing_qty"], 0.0)

    def test_near_expiry_seventh_slot(self):
        row = [
            _w(12, 100, "EVECARE"),
            _w(58, 100, "SYP"),
            _w(177, 100, "200"),
            _w(195, 100, "ML"),
            _w(255, 100, "27"),
            _w(302, 100, "0"),
            _w(344, 100, "1"),
            _w(386, 100, "1"),
            _w(431, 100, "6"),
            _w(468, 100, "21"),
            _w(510, 100, "19"),
        ]
        item = _assign_opbal_rec_sales_excess_row(row, self.centres)
        self.assertEqual(item["product_name"], "EVECARE SYP")
        self.assertEqual(item["packing"], "200 ML")
        self.assertEqual(item["opening_qty"], 27.0)
        self.assertEqual(item["sales_qty"], 6.0)
        self.assertEqual(item["closing_qty"], 21.0)
        self.assertEqual(item["expiry_damage_qty"], 19.0)

    def test_liv_52_keeps_digits_in_name(self):
        row = [
            _w(12, 100, "LIV"),
            _w(28, 100, "52"),
            _w(41, 100, "DS"),
            _w(56, 100, "SYP"),
            _w(177, 100, "200"),
            _w(195, 100, "ML"),
            _w(260, 100, "6"),
            _w(302, 100, "0"),
            _w(339, 100, "13"),
            _w(381, 100, "29"),
            _w(431, 100, "6"),
            _w(473, 100, "0"),
        ]
        item = _assign_opbal_rec_sales_excess_row(row, self.centres)
        self.assertEqual(item["product_name"], "LIV 52 DS SYP")
        self.assertEqual(item["opening_qty"], 6.0)
        self.assertEqual(item["sales_qty"], 6.0)
        self.assertEqual(item["closing_qty"], 0.0)


class TestOpbalRecSalesExcessPages(unittest.TestCase):
    def test_pages_parse_and_flag_off(self):
        words = [
            _w(12, 22, "STOCK"),
            _w(50, 22, "&"),
            _w(60, 22, "SALES"),
            _w(95, 22, "STATEMENT"),
            _w(280, 22, "SAU"),
            _w(303, 22, "PHARMA"),
            _w(12, 55, "PRODUCT"),
            _w(59, 55, "NAME"),
            _w(177, 55, "PACKING"),
            _w(235, 55, "OPBAL"),
            _w(286, 55, "REC."),
            _w(328, 67, "AVG."),
            _w(359, 67, "LST"),
            _w(377, 67, "MN"),
            _w(401, 67, "FOR"),
            _w(423, 67, "MN"),
            _w(449, 67, "TOTAL"),
            _w(484, 67, "EXCESS"),
            _w(527, 67, "Nr."),
            _w(542, 67, "EXP."),
            _w(12, 82, "HIMALAYA"),
            _w(67, 82, "ZANDRA"),
        ]
        # Three product rows
        y = 100
        for name, pack, nums in (
            ("ARJUNA TAB", "60TAB", (0, 0, 2, 0, 0, 0)),
            ("CYSTONE SYRUP", "200ML", (2, 0, 8, 6, 2, 0)),
            ("SEPTILIN TAB", "60S", (55, 0, 23, 21, 45, 10)),
        ):
            parts = name.split()
            x = 12.0
            for p in parts:
                words.append(_w(x, y, p))
                x += 40
            words.append(_w(177, y, pack))
            xs = (260, 302, 344, 386, 431, 473)
            for cx, n in zip(xs, nums):
                words.append(_w(cx, y, str(n)))
            y += 16

        pages = [{"text": SAU_TEXT, "words": words}]
        result = _parse_opbal_rec_sales_excess_words_pages(pages, "sau.pdf")
        self.assertIsNotNone(result)
        by_name = {i["product_name"]: i for i in result["line_items"]}
        self.assertEqual(by_name["CYSTONE SYRUP"]["sales_qty"], 2.0)
        self.assertEqual(by_name["SEPTILIN TAB"]["sales_qty"], 45.0)
        self.assertEqual(by_name["SEPTILIN TAB"]["closing_qty"], 10.0)
        self.assertEqual(
            result["totals"]["extra"]["extraction_method"],
            "opbal_rec_sales_excess_words",
        )

        with patch.dict(os.environ, {"STOCK_OPBAL_REC_SALES_EXCESS_WORDS": "false"}):
            self.assertIsNone(
                _parse_opbal_rec_sales_excess_words_pages(pages, "sau.pdf")
            )


class TestOpbalValueInThousandsFooter(unittest.TestCase):
    """E.& O.E. VALUE in 1,000s — statement money on qty-only OPBAL grids."""

    def test_parse_for_mn_sales_peels_nr_exp(self):
        # OPBAL REC AVG LST FOR TOTAL EXCESS Nr.EXP
        # 39.1+20.7-25.3 = 34.5 → FOR=sales, TOTAL=closing (×1000)
        blob = (
            "E.& O.E. VALUE in 1,000s "
            "39.1 20.7 87.7 218.0 25.3 34.5 8.4 0"
        )
        found = _parse_opbal_value_in_thousands_footer(blob)
        self.assertIsNotNone(found)
        self.assertEqual(found["opening_value"], 39100.0)
        self.assertEqual(found["purchase_value"], 20700.0)
        self.assertEqual(found["sales_value"], 25300.0)
        self.assertEqual(found["closing_value"], 34500.0)
        self.assertEqual(found["map_tag"], "for_total")

    def test_apply_fills_totals_and_flags(self):
        result = {
            "totals": {"sales_value": None, "closing_value": None, "extra": {"qty_only": True}},
            "line_items": [],
        }
        out = _apply_opbal_value_in_thousands_footer(
            result,
            "E.& O.E. VALUE in 1,000s 39.1 20.7 87.7 218.0 25.3 34.5 8.4 0",
        )
        self.assertEqual(out["totals"]["sales_value"], 25300.0)
        self.assertEqual(out["totals"]["closing_value"], 34500.0)
        extra = out["totals"]["extra"]
        self.assertTrue(extra.get("has_printed_sales_value"))
        self.assertEqual(
            extra.get("total_row_source"), "opbal_value_in_thousands_footer"
        )
        self.assertNotIn("no_sales_value", extra)
        self.assertEqual(extra.get("line_sales_value_sum"), 25300.0)

    def test_pages_apply_value_footer_from_words_row(self):
        # Fitz text order scrambles VALUE digits; words x-order is authoritative.
        text = SAU_TEXT + "\nVALUE in 1,000s\n39.1\n20.7\n25.3\n87.7\n218.0\n8.4\n0\n"
        words = [
            _w(12, 22, "STOCK"),
            _w(50, 22, "&"),
            _w(60, 22, "SALES"),
            _w(95, 22, "STATEMENT"),
            _w(12, 55, "PRODUCT"),
            _w(59, 55, "NAME"),
            _w(177, 55, "PACKING"),
            _w(235, 55, "OPBAL"),
            _w(286, 55, "REC."),
            _w(328, 67, "AVG."),
            _w(359, 67, "LST"),
            _w(377, 67, "MN"),
            _w(401, 67, "FOR"),
            _w(423, 67, "MN"),
            _w(449, 67, "TOTAL"),
            _w(484, 67, "EXCESS"),
            _w(527, 67, "Nr."),
            _w(542, 67, "EXP."),
        ]
        y = 100
        for name, pack, nums in (
            ("ARJUNA TAB", "60TAB", (0, 0, 2, 0, 0, 0)),
            ("CYSTONE SYRUP", "200ML", (2, 0, 8, 6, 2, 0)),
            ("SEPTILIN TAB", "60S", (55, 0, 23, 21, 45, 10)),
        ):
            parts = name.split()
            x = 12.0
            for p in parts:
                words.append(_w(x, y, p))
                x += 40
            words.append(_w(177, y, pack))
            for cx, n in zip((260, 302, 344, 386, 431, 473), nums):
                words.append(_w(cx, y, str(n)))
            y += 16
        # VALUE row — x-ordered like the live Metro PDF (incl. TOTAL 34.5).
        vy = y + 20
        words.extend(
            [
                _w(12, vy, "E.&"),
                _w(29, vy, "O.E."),
                _w(117, vy, "VALUE"),
                _w(149, vy, "in"),
                _w(159, vy, "1,000s"),
                _w(248, vy, "39.1"),
                _w(290, vy, "20.7"),
                _w(332, vy, "87.7"),
                _w(368, vy, "218.0"),
                _w(419, vy, "25.3"),
                _w(461, vy, "34.5"),
                _w(508, vy, "8.4"),
                _w(550, vy, "0"),
            ]
        )
        result = _parse_opbal_rec_sales_excess_words_pages(
            [{"text": text, "words": words}], "metro.pdf"
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["totals"]["sales_value"], 25300.0)
        self.assertEqual(result["totals"]["closing_value"], 34500.0)
        # Line items stay qty-only (no per-SKU Sale Val column).
        for item in result["line_items"]:
            self.assertIn(item.get("sales_value"), (None, 0, 0.0))


class TestOpbalSalesStockIdentity(unittest.TestCase):
    def test_for_mn_plus_total_under_stock(self):
        # AACTARIL: OPBAL8 REC72 AVG14 LST15 FOR15 TOTAL65 EXCESS37
        sales, closing, tag = _opbal_sales_stock_choose_sales_closing(
            8, 72, 15, 65, 37
        )
        self.assertEqual(tag, "for_total")
        self.assertEqual(sales, 15.0)
        self.assertEqual(closing, 65.0)

    def test_total_plus_excess_under_sales(self):
        # CYSTONE SAU: 2 0 8 6 2 0 → last three 6,2,0
        sales, closing, tag = _opbal_sales_stock_choose_sales_closing(2, 0, 6, 2, 0)
        self.assertEqual(tag, "total_excess")
        self.assertEqual(sales, 2.0)
        self.assertEqual(closing, 0.0)


class TestOpbalRecSalesExcessOcr(unittest.TestCase):
    def test_bs_pharma_ocr_line_uses_for_mn_not_avg(self):
        item = _parse_opbal_rec_sales_excess_ocr_line(
            "AACTARIL SOAP 75 GM 8 72 14 15 15 65 37"
        )
        self.assertIsNotNone(item)
        self.assertEqual(item["product_name"], "AACTARIL SOAP")
        self.assertEqual(item["opening_qty"], 8.0)
        self.assertEqual(item["receipts_qty"], 72.0)
        self.assertEqual(item["sales_qty"], 15.0)
        self.assertEqual(item["closing_qty"], 65.0)
        self.assertEqual(item["extra"].get("excess_qty"), 37.0)
        self.assertFalse(item.get("expiry_damage_qty"))

    def test_ocr_text_page_extracts_rows(self):
        text = """
STOCK & SALES STATEMENT    B. S. PHARMA    Page 1/2
For the month Sep 2026
PRODUCT NAME PACKING OPBAL REC. AVG. LST MN FOR MN TOTAL EXCESS Nr. EXP.
HIMALAYA WELLNESS CO{ZEALDIV}
AACTARIL SOAP 75 GM 8 72 14 15 15 65 37
ABANA TAB. 60'S 59 0 29 34 25 34 0
CONFIDO TABS. 60'S 187 0 22 17 36 151 107
"""
        result = _parse_opbal_rec_sales_excess_ocr_text(text, "36.jpg", "jpg")
        self.assertIsNotNone(result)
        by_name = {i["product_name"]: i for i in result["line_items"]}
        self.assertEqual(by_name["AACTARIL SOAP"]["sales_qty"], 15.0)
        self.assertEqual(by_name["AACTARIL SOAP"]["closing_qty"], 65.0)
        self.assertEqual(by_name["ABANA TAB."]["sales_qty"], 25.0)
        self.assertEqual(by_name["ABANA TAB."]["closing_qty"], 34.0)
        self.assertEqual(by_name["CONFIDO TABS."]["sales_qty"], 36.0)
        self.assertEqual(by_name["CONFIDO TABS."]["closing_qty"], 151.0)
        self.assertEqual(
            result["totals"]["extra"]["extraction_method"],
            "opbal_rec_sales_excess_ocr",
        )


if __name__ == "__main__":
    unittest.main()

"""Stock And Sales Report (Month) with Openi / Purcha / SaleQ / ClSto."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _is_stock_and_sales_report_month_text,
    _is_stock_sales_report_month_openi_text,
    _parse_stock_sales_report_month_openi_words,
)


def word(x, text, y, width=40):
    return (x, x + width, y, text)


HEADER_Y = 20
WORDS = [
    word(40, "Stock", 4, 50),
    word(100, "And", 4, 30),
    word(140, "Sales", 4, 50),
    word(200, "Report", 4, 60),
    word(270, "(Month)", 4, 70),
    word(360, "of", 4, 20),
    word(390, "Sep2026", 4, 70),
    word(10, "ProductName", HEADER_Y, 90),
    word(200, "Pack", HEADER_Y, 40),
    word(280, "Openi", HEADER_Y, 40),
    word(360, "Purcha", HEADER_Y, 50),
    word(440, "ILastS", HEADER_Y, 50),
    word(520, "Inst", HEADER_Y, 30),
    word(600, "SaleQ", HEADER_Y, 40),
    word(680, "ClSto", HEADER_Y, 40),
    word(780, "StockValu", HEADER_Y, 70),
    word(900, "T.SaleVal", HEADER_Y, 70),
    word(20, "KOFLET", 50, 60),
    word(90, "LOZENGES", 50, 80),
    word(200, "10'S", 50, 40),
    word(280, "155", 50, 30),
    word(360, "12.00", 50, 40),
    word(440, "0", 50, 15),
    word(520, "1", 50, 15),
    word(600, "154", 50, 30),
    word(780, "2431.82", 50, 60),
    word(900, "17.15", 50, 40),
    word(20, "ASHWAGANDHA", 80, 100),
    word(130, "TAB", 80, 30),
    word(200, "60'S", 80, 40),
    word(280, "240.00", 80, 50),
    word(360, "61.00", 80, 40),
    word(440, "0", 80, 15),
    word(600, "183", 80, 30),
    word(680, "57", 80, 20),
    word(780, "10060.50", 80, 70),
    word(900, "34788.57", 80, 70),
    word(280, "2065", 120, 40),
    word(360, "1188.0", 120, 50),
    word(440, "292.00", 120, 50),
    word(520, "0", 120, 15),
    word(600, "1081", 120, 40),
    word(680, "2172", 120, 40),
    word(780, "275042.35", 120, 80),
    word(900, "176627.56", 120, 80),
]


class TestStockSalesReportMonthOpeni(unittest.TestCase):
    def test_header_is_not_the_opstk_month_report(self):
        blob = " ".join(item[3] for item in WORDS)
        self.assertTrue(_is_stock_sales_report_month_openi_text(blob))
        self.assertFalse(_is_stock_and_sales_report_month_text(blob))
        classic = (
            "Stock And Sales Report (Month)\n"
            "ProductName Pack OpStk Rcpt Sales Cl.Stk SalesValue StockValue\n"
        )
        self.assertFalse(_is_stock_sales_report_month_openi_text(classic))
        self.assertTrue(_is_stock_and_sales_report_month_text(classic))

    def test_blank_closing_stays_missing_and_sale_stays_154(self):
        parsed = _parse_stock_sales_report_month_openi_words(WORDS, "22200.pdf")
        self.assertIsNotNone(parsed)
        rows = {item["product_name"]: item for item in parsed["line_items"]}
        loz = rows["KOFLET LOZENGES"]
        self.assertEqual(loz["packing"], "10'S")
        self.assertEqual(loz["opening_qty"], 155)
        self.assertEqual(loz["receipts_qty"], 12)
        self.assertEqual(loz["sales_qty"], 154)
        self.assertEqual(loz["sales_value"], 17.15)
        self.assertIsNone(loz["closing_qty"])
        self.assertEqual(loz["closing_value"], 2431.82)
        self.assertEqual(loz["extra"]["field_source"]["closing_qty"], "missing")
        self.assertEqual(loz["extra"]["last_month_sale"], 0)
        self.assertEqual(loz["extra"]["inst_qty"], 1)

        ashw = rows["ASHWAGANDHA TAB"]
        self.assertEqual(ashw["opening_qty"], 240)
        self.assertEqual(ashw["receipts_qty"], 61)
        self.assertEqual(ashw["sales_qty"], 183)
        self.assertEqual(ashw["closing_qty"], 57)
        self.assertEqual(ashw["sales_value"], 34788.57)
        self.assertIsNone(ashw["extra"].get("inst_qty"))

        self.assertEqual(parsed["totals"]["sales_value"], 176627.56)
        self.assertEqual(parsed["totals"]["closing_value"], 275042.35)
        self.assertEqual(parsed["period_from"], "2026-09-01")
        self.assertEqual(parsed["period_to"], "2026-09-30")


if __name__ == "__main__":
    unittest.main()

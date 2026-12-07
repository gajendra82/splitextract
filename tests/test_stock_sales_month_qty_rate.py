"""Stock & Sales Statement with Jul/Aug/Sep qty and a sale rate."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _is_stock_sales_month_qty_rate_text,
    _is_stock_sales_packg_opening_prev_text,
    _parse_stock_sales_month_qty_rate_statement,
)


SAMPLE = """
SHREE SHANJAY PHARMA - MADURAI
Stock & Sales Statement for the Period 01/09/2026 - 30/09/2026
Company Name: HIMALAYA OTX
Item Name Packing OP STK PUR QTY PUR FREE SALE RETN SALES QTY Jul Aug Sep SALE RATE SALE FREE CL STK EXP ORD QTY
ASWAGANDHA TAB 60'S 64 - - - 211 122 26 198.10 - 38 - -
GASEX TAB 100'S 109 300 - - 2056 445 359 156.96 - 50 - -
KOFLET LOZENGES 60+15fre 60 - - - - 84 5 99.04 - 55 - -
Opening Value : 3,31,046.27 Purchase Value : 63,754.24 Purchase Return Value : 0.00
Closing Value : 1,81,019.76 Sales Value : 2,02,383.69 Sales Return Value : 392.38
July Sales : 4,37,619.46 Free Offer Value : 781.76
August Sales : 1,94,688.28
"""


class TestStockSalesMonthQtyRate(unittest.TestCase):
    def test_header_is_not_the_prev_sales_grid(self):
        self.assertTrue(_is_stock_sales_month_qty_rate_text(SAMPLE))
        self.assertFalse(_is_stock_sales_packg_opening_prev_text(SAMPLE))

    def test_september_qty_stays_sales_and_rate_stays_off_value(self):
        parsed = _parse_stock_sales_month_qty_rate_statement(
            SAMPLE, "21775.png", "png"
        )
        self.assertIsNotNone(parsed)
        rows = {item["product_name"]: item for item in parsed["line_items"]}
        gasex = rows["GASEX TAB"]
        self.assertEqual(gasex["opening_qty"], 109)
        self.assertEqual(gasex["receipts_qty"], 300)
        self.assertEqual(gasex["sales_qty"], 359)
        self.assertIsNone(gasex["sales_value"])
        self.assertEqual(gasex["closing_qty"], 50)
        self.assertIsNone(gasex["closing_value"])
        self.assertEqual(gasex["extra"]["sale_rate"], 156.96)
        self.assertEqual(gasex["extra"]["jul_sales_qty"], 2056)
        self.assertEqual(gasex["extra"]["aug_sales_qty"], 445)
        self.assertEqual(gasex["packing"], "100'S")

        koflet = rows["KOFLET LOZENGES"]
        self.assertEqual(koflet["packing"], "60+15fre")
        self.assertEqual(koflet["sales_qty"], 5)
        self.assertEqual(koflet["closing_qty"], 55)
        self.assertEqual(koflet["extra"]["aug_sales_qty"], 84)
        self.assertEqual(koflet["extra"]["jul_sales_qty"], 0)

        self.assertEqual(parsed["totals"]["sales_value"], 202383.69)
        self.assertEqual(parsed["totals"]["closing_value"], 181019.76)
        self.assertEqual(parsed["totals"]["extra"]["opening_value"], 331046.27)
        self.assertEqual(parsed["totals"]["extra"]["receipts_value"], 63754.24)
        self.assertEqual(parsed["period_from"], "2026-09-01")
        self.assertEqual(parsed["period_to"], "2026-09-30")
        self.assertEqual(
            parsed["totals"]["extra"]["extraction_method"],
            "stock_sales_month_qty_rate",
        )


if __name__ == "__main__":
    unittest.main()

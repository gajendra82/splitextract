"""Final FOOTER_ROW_DROPPED filter: chrome/total/report rows, not Total Care SKUs."""

from __future__ import annotations

import logging
import unittest

from services.sales_statement_extractor import (
    _drop_footer_chrome_line_items,
    _is_footer_chrome_product_name,
)
from services.stock_equation_summary import attach_stock_equation_summary


class FooterChromeNameTests(unittest.TestCase):
    def test_known_footer_and_report_rows_detected(self):
        for name in (
            "Total sales in this period :",
            "Total closing stock (Sales value)",
            "Total closing stock (Sales",
            "This PDF Report is created from Medica",
            "GRAND TOTAL",
            "Grand Totals",
            "Sub Total",
            "TOTAL",
            "Total:",
            "Page Total",
            "GroupTotal",
            "Page 1 of 3",
            "Printed by: Admin",
            "Printed on 01/11/2026",
            "Report generated on 01-Nov-2026",
            "Powered By SwilERP for Retail, Distribution",
            "Powered by SmartPharma360™ Taken by: Taken at:",
        ):
            with self.subTest(name=name):
                self.assertTrue(_is_footer_chrome_product_name(name), name)

    def test_product_names_containing_total_kept(self):
        for name in (
            "TOTAL CARE",
            "TOTAL CARE BABY PANTS L",
            "TOTALINE SYRUP",
            "NEW BORN TOTAL CARE BABY",
            "BONNISAN DROPS",
            "GASEX TAB",
        ):
            with self.subTest(name=name):
                self.assertFalse(_is_footer_chrome_product_name(name), name)


class DropFooterChromeLineItemsTests(unittest.TestCase):
    def test_drops_medica_and_period_footers_only(self):
        result = {
            "source_file": "42912.pdf",
            "line_items": [
                {
                    "product_name": "BONNISAN DROP",
                    "opening_qty": 62.0,
                    "sales_qty": 25.0,
                    "closing_qty": 39.0,
                    "sales_value": 1834.0,
                },
                {
                    "product_name": "Total sales in this period :",
                    "opening_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                },
                {
                    "product_name": "Total closing stock (Sales value)",
                    "opening_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                },
                {
                    "product_name": "This PDF Report is created from Medica",
                    "opening_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                },
                {
                    "product_name": "TOTAL CARE BABY PANTS L",
                    "opening_qty": 1.0,
                    "sales_qty": 0.0,
                    "closing_qty": 1.0,
                },
            ],
            "totals": {"extra": {}},
        }
        with self.assertLogs(level=logging.INFO) as captured:
            out = _drop_footer_chrome_line_items(result)
        names = [i["product_name"] for i in out["line_items"]]
        self.assertEqual(
            names, ["BONNISAN DROP", "TOTAL CARE BABY PANTS L"]
        )
        self.assertEqual(out["totals"]["extra"].get("footer_chrome_rows_dropped"), 3)
        dropped_logs = [
            r for r in captured.output if "FOOTER_ROW_DROPPED" in r
        ]
        self.assertEqual(len(dropped_logs), 3)

    def test_validation_runs_after_drop(self):
        result = {
            "line_items": [
                {
                    "product_name": "GASEX TAB",
                    "opening_qty": 8.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 8.0,
                },
                {
                    "product_name": "Total sales in this period :",
                    "opening_qty": 0.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 0.0,
                },
            ],
            "totals": {"extra": {}},
        }
        cleaned = _drop_footer_chrome_line_items(result)
        attached = attach_stock_equation_summary(cleaned)
        self.assertEqual(len(attached["line_items"]), 1)
        self.assertIn("validation", attached)
        self.assertEqual(attached["validation"].get("checkable_lines"), 1)


if __name__ == "__main__":
    unittest.main()

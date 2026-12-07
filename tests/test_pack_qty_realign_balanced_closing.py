"""A printed zero closing that already balances is not moved into sales."""

from __future__ import annotations

import unittest

from services.stock_vision_table import _repair_pack_shifted_open_issue_close


def _item(**fields):
    extra = fields.pop("extra", {})
    item = dict(fields)
    item["extra"] = extra
    return item


class PackQtyRealignBalancedClosingTests(unittest.TestCase):
    def test_full_sell_through_keeps_printed_sales_and_zero_closing(self):
        # TENTEX: OpStk 100, Rcpt 0, Sales 100, Closing Stock 0.
        item = _item(
            product_name="TENTEX -- ROYAL-- CAPS 10'S",
            opening_qty=100,
            receipts_qty=0,
            sales_qty=100,
            closing_qty=0,
            closing_value=0,
            extra={
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "sales_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "printed",
                },
                "vision_column_headers": [
                    "ProductName",
                    "Packing",
                    "OpStk",
                    "Rcpt",
                    "Sales",
                    "Closing Stock",
                    "Stock Value",
                ],
            },
        )
        self.assertFalse(_repair_pack_shifted_open_issue_close(item))
        self.assertEqual(item["sales_qty"], 100)
        self.assertEqual(item["closing_qty"], 0)
        self.assertEqual(item["receipts_qty"], 0)
        self.assertEqual(item["extra"]["field_source"]["purchase_qty"], "printed")

    def test_missing_closing_still_reslots_issue_and_close(self):
        # OPEN|ISSUE|CLOSE read as receipt=issue and sales=closing.
        item = _item(
            product_name="SAMPLE TAB",
            opening_qty=10,
            receipts_qty=4,
            sales_qty=6,
            closing_qty=None,
            extra={
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "sales_qty": "printed",
                    "closing_qty": "missing",
                }
            },
        )
        self.assertTrue(_repair_pack_shifted_open_issue_close(item))
        self.assertEqual(item["sales_qty"], 4)
        self.assertEqual(item["closing_qty"], 6)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["extra"]["field_source"]["purchase_qty"], "missing")


if __name__ == "__main__":
    unittest.main()

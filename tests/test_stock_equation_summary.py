"""Production validation summary reads lines and does not rewrite them."""
from __future__ import annotations

import unittest

from services.stock_equation_summary import (
    attach_stock_equation_summary,
    stock_equation_summary,
)


def _row(name, opening, receipt, sales, closing):
    return {
        "product_name": name,
        "opening_qty": opening,
        "receipts_qty": receipt,
        "sales_qty": sales,
        "closing_qty": closing,
        "extra": {},
    }


class StockEquationSummaryTests(unittest.TestCase):
    def test_balanced_lines_pass(self):
        items = [
            _row("Ashwagandha", 10, 0, 4, 6),
            _row("Bonnisan", 2, 50, 2, 50),
            _row("Liv 52", 0, 0, 0, 0),
        ]
        summary = stock_equation_summary(items)
        self.assertEqual(summary["checkable_lines"], 3)
        self.assertEqual(summary["stock_equation_pass_pct"], 100.0)
        self.assertFalse(summary["not_checkable"])

    def test_blank_sales_is_not_checkable_and_printed_zero_is(self):
        items = [
            _row("Printed zero", 0, 0, 0, 0),
            _row("Not printed", 10, 0, None, 10),
            _row("Scheme goods", 1, 0, 9, 0),
        ]
        items[2]["product_name"] = "Scheme bonus"
        summary = stock_equation_summary(items)
        self.assertEqual(summary["checkable_lines"], 1)
        self.assertTrue(summary["not_checkable"])
        self.assertEqual(summary["stock_equation_pass_pct"], 100.0)

    def test_fewer_than_three_checkable_lines_is_flagged(self):
        summary = stock_equation_summary([_row("A", 5, 0, 1, 4), _row("B", 5, 0, 1, 4)])
        self.assertEqual(summary["checkable_lines"], 2)
        self.assertTrue(summary["not_checkable"])

    def test_attach_does_not_change_quantities(self):
        item = _row("Liv 52", 21, 70, 84, 7)
        result = {"line_items": [item]}
        attached = attach_stock_equation_summary(result)
        self.assertEqual(item["sales_qty"], 84)
        self.assertEqual(attached["validation"]["checkable_lines"], 1)
        self.assertEqual(attached["validation"]["stock_equation_pass_pct"], 100.0)

    def test_purchase_return_and_other_outflow_balance_a_printed_zero_sale(self):
        # 30365: SALE is a printed dash, P.RETURN is 57, opening 57, closing 0.
        returned = _row("Ashwagandha Tablets", 57, 0, 0, 0)
        returned["purchase_return_qty"] = 57
        other = _row("Arjuna", 10, 0, 2, 4)
        other["others_out_qty"] = 4
        plain = _row("Bonnisan", 2, 50, 2, 50)
        summary = stock_equation_summary([returned, other, plain])
        self.assertEqual(summary["checkable_lines"], 3)
        self.assertEqual(summary["stock_equation_pass_pct"], 100.0)
        self.assertEqual(returned["sales_qty"], 0)
        self.assertEqual(returned["purchase_return_qty"], 57)

    def test_missing_purchase_return_stays_checkable(self):
        summary = stock_equation_summary(
            [
                _row("A", 10, 0, 4, 6),
                _row("B", 2, 50, 2, 50),
                _row("C", 0, 0, 0, 0),
            ]
        )
        self.assertEqual(summary["checkable_lines"], 3)
        self.assertEqual(summary["stock_equation_pass_pct"], 100.0)

    def test_empty_statement_is_not_checkable(self):
        summary = stock_equation_summary([])
        self.assertIsNone(summary["stock_equation_pass_pct"])
        self.assertEqual(summary["checkable_lines"], 0)
        self.assertTrue(summary["not_checkable"])

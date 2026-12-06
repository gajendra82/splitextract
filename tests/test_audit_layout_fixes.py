"""Layout-family fixes found by the stockist audit (Oct 2026, ZEAL / Vijay Dixit).

1. Unlabeled trailing number after CLOSING must not overwrite closing_qty
   (OPENING|RECEIPT|ISSUE|CLOSING + LMS/value-in-K column; audit #30455, #28826).
2. A purchase register (SUPPLIER NAME | INVOICE NO. ...) under the grid ends it.
3. Bare money footers ("VALUE 208115.10") are not products.
"""

from __future__ import annotations

import unittest

from services.stock_header_resolver import _assign_cells_by_column_bands
from services.stock_native_resolver import build_line_items_from_tokens

# x centres of a qty-only grid: name, OPENING, RECEIPT, ISSUE, CLOSING (pitch 0.1)
CENTERS = [
    (0, 0.15, "product_name"),
    (1, 0.50, "opening_qty"),
    (2, 0.60, "receipts_qty"),
    (3, 0.70, "sales_qty"),
    (4, 0.80, "closing_qty"),
]


def _tok(text, x, idx=None):
    t = {"text": text, "x": x}
    if idx is not None:
        t["col_index"] = idx
    return t


def _fields(tokens):
    fields = {c: None for _i, _x, c in CENTERS}
    return _assign_cells_by_column_bands(tokens, CENTERS, 0.10, fields)["fields"]


class TestUnlabeledTrailingColumn(unittest.TestCase):
    def test_trailing_number_does_not_replace_closing(self):
        # "LIV 52 TAB.  92  -  2  90   7"  (7 printed after CLOSING, no header)
        f = _fields([_tok("LIV 52 TAB.", 0.12), _tok("92", 0.50), _tok("-", 0.60),
                     _tok("2", 0.70), _tok("90", 0.81), _tok("7", 0.88)])
        self.assertEqual(f["closing_qty"], "90")
        self.assertEqual(f["opening_qty"], "92")

    def test_lone_far_right_closing_is_kept(self):
        # Only one token in the last band: never dropped, even if right-shifted.
        f = _fields([_tok("PILEX TAB", 0.12), _tok("10", 0.50), _tok("-", 0.60),
                     _tok("3", 0.70), _tok("7", 0.89)])
        self.assertEqual(f["closing_qty"], "7")

    def test_decimal_amount_near_header_does_not_replace_right_aligned_closing(self):
        # Review case: Sal.Amt 520.50 bleeds next to the CLOSING header and the
        # real closing qty 6 is printed far right - keep the existing rule ('6').
        centers = [(0, 0.15, "product_name"), (1, 2.0, "sales_qty"), (2, 3.0, "closing_qty")]
        fields = {c: None for _i, _x, c in centers}
        out = _assign_cells_by_column_bands(
            [_tok("ABANA", 0.1), _tok("4", 2.0), _tok("520.50", 2.85), _tok("6", 3.35)],
            centers, 0.5, fields,
        )["fields"]
        self.assertEqual(out["closing_qty"], "6")

    def test_dash_closing_kept_over_trailing_zero(self):
        f = _fields([_tok("LUKOL TAB.", 0.12), _tok("-", 0.50), _tok("-", 0.60),
                     _tok("-", 0.70), _tok("-", 0.80), _tok("0", 0.88)])
        self.assertEqual(f["closing_qty"], "-")


COLUMNS = [
    {"col_index": 0, "canonical": "product_name", "header_text": "ITEM DESCRIPTION"},
    {"col_index": 1, "canonical": "opening_qty", "header_text": "OPENING"},
    {"col_index": 2, "canonical": "receipts_qty", "header_text": "RECEIPT"},
    {"col_index": 3, "canonical": "sales_qty", "header_text": "ISSUE"},
    {"col_index": 4, "canonical": "closing_qty", "header_text": "CLOSING"},
]


def _row(*cells):
    return [{"text": str(c), "col_index": i} for i, c in enumerate(cells)]


class TestGridTerminators(unittest.TestCase):
    def test_purchase_register_ends_grid(self):
        rows = [
            _row("GASEX SYP ELACHI", 44, "-", 3, 41),
            _row("SUPPLIER NAME INVOICE NO. DATE RECEIVE DATE AMOUNT"),
            _row("HIMALAYA WELLNESS COMPANY", 5096112897, "-", "-", 168517),
        ]
        items = build_line_items_from_tokens(COLUMNS, rows)
        names = [i["product_name"] for i in items]
        self.assertEqual(names, ["GASEX SYP ELACHI"])

    def test_second_company_grid_after_register_is_kept(self):
        rows = [
            _row("GASEX SYP ELACHI", 44, "-", 3, 41),
            _row("SUPPLIER NAME INVOICE NO. DATE RECEIVE DATE AMOUNT"),
            _row("HIMALAYA WELLNESS COMPANY *DN1234 05/10/2026", 12345),
            _row("HIMALAYA ZEAL"),
            _row("LIV 52 TAB", 10, 5, 3, 12),
        ]
        items = build_line_items_from_tokens(COLUMNS, rows)
        names = [i["product_name"] for i in items]
        self.assertIn("GASEX SYP ELACHI", names)
        self.assertIn("LIV 52 TAB", names)
        self.assertFalse(any("DN1234" in n or "SUPPLIER" in n for n in names), names)

    def test_bare_value_footer_is_not_a_product(self):
        rows = [_row("GASEX SYP ELACHI", 44, "-", 3, 41), _row("VALUE 208115.10")]
        items = build_line_items_from_tokens(COLUMNS, rows)
        self.assertEqual([i["product_name"] for i in items], ["GASEX SYP ELACHI"])


if __name__ == "__main__":
    unittest.main()

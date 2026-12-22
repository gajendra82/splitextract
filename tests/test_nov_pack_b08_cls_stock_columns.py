"""B08: "Stock and sales Statement" printed Open. Qty | Purch. | Sales Ret. |
Sales & DC | Misc. Out | Cls. Stock | Closing Value | Sales Value.

The general reader took Sales & DC from the Cls. Stock column and swapped the two
printed totals (statements 35707, 35708, 35191, ...). The format-gated reader reads
each column where it is printed and must tie to the printed Grand Total.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("ENABLE_EXTRACTION_CACHE", "false")
os.environ.setdefault("ENABLE_GEMINI_EXTRACTION_FALLBACK", "false")

import fitz  # noqa: E402

from services import stock_format_fallbacks as fb  # noqa: E402
from services.sales_statement_extractor import empty_line_item  # noqa: E402

EDGES = (228, 277, 319, 367, 403, 440, 505, 575)  # right edge of each column


def _pdf(rows, second_header_split=False, header=True):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    def put(x, y, text, right=None):
        if right is not None:
            x = right - fitz.get_text_length(text, fontsize=6)
        page.insert_text((x, y + 8), text, fontsize=6)

    put(261, 8, "TEST TRADERS")
    put(7, 31, "Company : HIMALAYA (ZANDRA)")
    if header:
        for x, w in ((7, "Particulars"), (151, "Pkg."), (201, "Open."), (243, "Purch."),
                     (291, "Sales"), (339, "Sales"), (375, "Misc."), (416, "Cls."),
                     (478, "Closing"), (555, "Sales")):
            put(x, 45, w)
        for x, w in ((206, "Qty."), (296, "Ret."), (344, "&"), (356, "DC"), (386, "Out"),
                     (411, "Stock"), (489, "Value"), (555, "Value")):
            put(x, 53 if not (second_header_split and w == "Value" and x == 555) else 49, w)
    y = 70
    total_sales_value = total_closing_value = 0.0
    for name, pack, cells in rows:
        put(7, y, name)
        put(151, y, pack)
        for edge, cell in zip(EDGES, cells):
            if cell is not None:
                put(0, y, cell, right=edge)
        y += 12
    for cells in [c for *_, c in rows]:
        total_closing_value += float((cells[6] or "0").replace(",", "")) if cells[6] not in (None, "-") else 0.0
        total_sales_value += float((cells[7] or "0").replace(",", "")) if cells[7] not in (None, "-") else 0.0
    put(355, y + 20, "Category Total")
    put(0, y + 20, f"{total_closing_value:.2f}", right=505)
    put(0, y + 20, f"{total_sales_value:.2f}", right=575)
    put(319, y + 30, "Grand Total.")
    put(0, y + 30, f"{total_closing_value:.2f}", right=505)
    put(0, y + 30, f"{total_sales_value:.2f}", right=575)
    return doc, total_sales_value


ROWS = [
    ("ALPHA DROPS.", "30ML", ("120", "-", "-", "-", "-", "120", "8966.00", "-")),
    ("BETA LIQ.", "100ML", ("62", "-", "-", "6", "-", "56", "3796.80", "406.80")),
    ("GAMMA TAB.", "1X60", ("54", "-", "2", "10", "-", "46", "6541.56", "1500.00")),
    ("DELTA SYP.", "200ML", ("25", "-", "-", "25", "-", None, None, "2457.00")),  # blank cells
    ("EPSILON CAPS.", "1X30", ("37", "4", "-", "8", "1", "32", "5423.09", "700.50")),
    ("ZETA TAB.", "1X10", ("11", "-", "-", "-", "-", "11", "1610.62", "-")),
]


class ClsStockColumns(unittest.TestCase):
    def _read(self, **kw):
        doc, total = _pdf(ROWS, **kw)
        return fb._read_cls_stock_columns(doc, "", {}, empty_line_item), total

    def test_columns_are_read_where_printed(self):
        read, total = self._read()
        self.assertIsNotNone(read)
        items, printed = read
        self.assertEqual(len(items), 6)
        self.assertAlmostEqual(printed, total, places=2)
        beta = items[1]
        self.assertEqual((beta["opening_qty"], beta["sales_qty"], beta["closing_qty"]), (62.0, 6.0, 56.0))
        self.assertEqual(beta["sales_value"], 406.8)
        self.assertEqual(beta["closing_value"], 3796.8)
        gamma = items[2]
        self.assertEqual(gamma["extra"]["sales_return"], 2.0)
        epsilon = items[4]
        self.assertEqual((epsilon["receipts_qty"], epsilon["extra"]["misc_out"]), (4.0, 1.0))

    def test_blank_cells_stay_in_their_column(self):
        items, _ = self._read()[0]
        delta = items[3]
        self.assertEqual((delta["sales_qty"], delta["closing_qty"], delta["sales_value"]), (25.0, 0.0, 2457.0))
        self.assertEqual(delta["closing_value"], 0.0)

    def test_packing_is_separate_from_name(self):
        items, _ = self._read()[0]
        self.assertEqual((items[0]["product_name"], items[0]["packing"]), ("ALPHA DROPS.", "30ML"))

    def test_header_word_printed_lower_still_matches(self):
        self.assertIsNotNone(self._read(second_header_split=True)[0])

    def test_other_header_is_left_alone(self):
        doc, _ = _pdf(ROWS, header=False)
        self.assertIsNone(fb._read_cls_stock_columns(doc, "", {}, empty_line_item))

    def test_row_breaking_stock_identity_is_refused(self):
        bad = list(ROWS)
        bad[1] = ("BETA LIQ.", "100ML", ("62", "-", "-", "6", "-", "50", "3796.80", "406.80"))
        doc, _ = _pdf(bad)
        self.assertIsNone(fb._read_cls_stock_columns(doc, "", {}, empty_line_item))


if __name__ == "__main__":
    unittest.main()

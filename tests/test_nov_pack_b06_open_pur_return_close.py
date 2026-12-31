"""B06: "STOCK STATEMENT" printed PRODUCT | OPEN | PUR. | RETURN | PUR.RET | SALES | CLOSE.

Blank cells print nothing, so the general reader dropped rows (statement 43095 kept
47 of 56 products and half of the sales). The gated reader places each number under
its printed heading and requires open + pur - return - pur.ret - sales = close.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("ENABLE_EXTRACTION_CACHE", "false")
os.environ.setdefault("ENABLE_GEMINI_EXTRACTION_FALLBACK", "false")

import fitz  # noqa: E402

from services import stock_format_fallbacks as fb  # noqa: E402
from services.sales_statement_extractor import empty_line_item  # noqa: E402

STARTS = (225, 288, 342, 420, 486, 549)
RIGHT = (248, 316, 384, 452, 519, 587)


def _pdf(rows, header=True):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    def put(x, y, text, right=None):
        if right is not None:
            x = right - fitz.get_text_length(text, fontsize=6)
        page.insert_text((x, y + 8), text, fontsize=6)

    put(136, 5, "TEST MEDICAL AGENCIES")
    put(0, 25, "STOCK STATEMENT : HIMALAYA DRUG CO.(ZANDRA) 01/11/2026-30/11/2026")
    if header:
        put(0, 40, "PRODUCT")
        for x, w in zip(STARTS, ("OPEN", "PUR.", "RETURN", "PUR.RET", "SALES", "CLOSE")):
            put(x, 40, w)
    y = 55
    for name, pack, cells in rows:
        put(0, y, name)
        put(158, y, pack)
        for edge, cell in zip(RIGHT, cells):
            if cell is not None:
                put(0, y, cell, right=edge)
        y += 12
    put(0, y + 10, "2798015.50", right=521)
    return doc


ROWS = [
    ("Bonnisan-Drops", "30ml", ("10", None, None, None, "10", None)),
    ("Bonnisan-Liq-100ml", "100m", ("186", None, None, None, "186", None)),
    ("Bonnisan-Liq-200ml", "200m", ("471", None, None, None, "454", "17")),
    ("Liv-52-Ds-Tab", "60s", ("1238", "9000", "1", None, "7233", "3004")),
    ("Liv.52-Drops", "60ml", (None, "700", None, None, "684", "16")),
    ("Cystone-Syp", "200m", None),  # product with no movement prints no numbers
    ("Himplasia-Tablet", "30", ("264", None, None, None, "219", "45")),
]
ROWS[5] = ("Cystone-Syp", "200m", (None,) * 6)


class OpenPurReturnClose(unittest.TestCase):
    def test_every_row_is_read_under_its_heading(self):
        items = fb._read_open_pur_return_close(_pdf(ROWS), empty_line_item)
        self.assertEqual(len(items), 7)
        by = {i["product_name"]: i for i in items}
        liv = by["Liv-52-Ds-Tab"]
        self.assertEqual(
            (liv["opening_qty"], liv["receipts_qty"], liv["sales_qty"], liv["closing_qty"]),
            (1238.0, 9000.0, 7233.0, 3004.0),
        )
        self.assertEqual(liv["extra"]["purchase_return"], 1.0)
        self.assertEqual(by["Bonnisan-Liq-100ml"]["sales_qty"], 186.0)
        self.assertEqual(by["Bonnisan-Liq-100ml"]["closing_qty"], 0.0)
        self.assertEqual(sum(i["sales_qty"] for i in items), 10 + 186 + 454 + 7233 + 684 + 219)

    def test_replaces_a_reader_that_lost_rows(self):
        doc = _pdf(ROWS)
        old = []
        for name in ("Bonnisan-Drops", "Himplasia-Tablet"):
            item = empty_line_item()
            item["product_name"] = name
            item["sales_qty"] = 1.0
            old.append(item)
        out = fb._open_pur_return_fallback({"line_items": old, "totals": {}}, doc, "x.pdf", empty_line_item)
        self.assertIsNotNone(out)
        self.assertEqual(len(out["line_items"]), 7)
        self.assertEqual(out["totals"]["extra"]["sales_qty"], 8786.0)

    def test_leaves_rows_that_already_agree(self):
        doc = _pdf(ROWS)
        same = fb._read_open_pur_return_close(doc, empty_line_item)
        self.assertIsNone(fb._open_pur_return_fallback({"line_items": same, "totals": {}}, doc, "x.pdf", empty_line_item))

    def test_other_header_is_left_alone(self):
        self.assertIsNone(fb._open_pur_return_fallback({"line_items": [], "totals": {}}, _pdf(ROWS, header=False), "x.pdf", empty_line_item))

    def test_row_that_does_not_reconcile_refuses_the_page(self):
        bad = list(ROWS)
        bad[3] = ("Liv-52-Ds-Tab", "60s", ("1238", "9000", "1", None, "7233", "3000"))
        self.assertIsNone(fb._read_open_pur_return_close(_pdf(bad), empty_line_item))


if __name__ == "__main__":
    unittest.main()

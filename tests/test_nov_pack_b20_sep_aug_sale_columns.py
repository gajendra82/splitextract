"""B20: "Stock and Sales Statement" with Op, Op val, Purc, Purc val, S.R. qty, Sale,
Sep sale, Aug sale, Sa val, Cl qty, Cl val, NM 60D qty (statement 38884).

The text PDF fell through to Tesseract and returned one row. Money cells print a few
points below the quantities and blank cells print nothing; the gated reader assigns
numbers by right edge, requires Op + Purc + S.R. - Sale = Cl on every row and ties to
the printed Totals "Sa val".
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("ENABLE_EXTRACTION_CACHE", "false")
os.environ.setdefault("ENABLE_GEMINI_EXTRACTION_FALLBACK", "false")

import fitz  # noqa: E402

from services import stock_format_fallbacks as fb  # noqa: E402
from services.sales_statement_extractor import empty_line_item  # noqa: E402

EDGES = (342, 394, 428, 480, 513, 547, 592, 638, 690, 724, 776, 812)


def _pdf(rows, totals_sa_val=None, drop_header=False):
    doc = fitz.open()
    page = doc.new_page(width=841, height=595)

    def put(x, y, text, right=None):
        if right is not None:
            x = right - fitz.get_text_length(text, fontsize=6)
        page.insert_text((x, y + 6), text, fontsize=6)

    put(365, 19, "ANAND PHARMA")
    if not drop_header:
        for x, yy, w in (
            (25, 47, "Product"), (61, 47, "Name"), (178, 47, "Unit"), (224, 47, "Comp"),
            (269, 47, "Pack"), (269, 50, "desc"), (330, 47, "Op"), (369, 47, "Op"), (383, 47, "val"),
            (409, 47, "Purc"), (446, 47, "Purc"), (468, 47, "val"), (496, 47, "S.R."),
            (500, 51, "qty"), (530, 47, "Sale"), (558, 47, "Sep"), (576, 47, "sale"),
            (605, 47, "Aug"), (622, 47, "sale"), (666, 47, "Sa"), (679, 47, "val"),
            (700, 47, "Cl"), (710, 47, "qty"), (735, 47, "Cl"), (750, 47, "val"),
            (790, 47, "NM"), (795, 50, "60D"), (799, 54, "qty"),
        ):
            put(x, yy, w)
    y = 75
    sa_total = 0.0
    for name, unit, cells in rows:
        put(25, y, name)
        put(178, y, unit)
        put(224, y, "HIMAL")
        for i, cell in enumerate(cells):
            if cell is None:
                continue
            # money cells (op val, purc val, sa val, cl val) sit a few points lower
            dy = 3 if i in (1, 3, 8, 10) else 0
            put(0, y + dy, cell, right=EDGES[i])
        if cells[8]:
            sa_total += float(cells[8])
        y += 14
    put(58, y + 20, "Totals")
    put(0, y + 20, f"{(totals_sa_val if totals_sa_val is not None else sa_total):.2f}", right=690)
    return doc, sa_total


ROWS = [
    ("BONNISAN DROPS", "30ML", ("2", "216.00", "0", "0.00", "0", "2", "0", "2", "149.00", "0", "89.00", "0")),
    ("BONNISAN LIQ", "100ML", ("0", "-7.00", "10", "576.00", "0", "4", "0", "5", "271.00", "6", "339.00", "0")),
    ("BONNISPAZ DROPS", "15ML", ("10", "524.00", None, None, None, None, None, "4", "0.00", "10", "524.00", "10")),
    ("CYSTONE TAB", "60", ("41", "6557.00", "0", "0.00", "1", "20", "26", "12", "3655.00", "22", "3532.00", "0")),
    ("EVECARE CAP", "30", ("5", "100.00", None, None, None, "1", None, None, "20.00", "4", "80.00", None)),
    ("GERIFORTE TAB", "60", ("3", "30.00", None, None, None, None, None, None, None, "3", "30.00", None)),
]


class SepAugSaleColumns(unittest.TestCase):
    def test_rows_columns_and_total(self):
        doc, sa_total = _pdf(ROWS)
        items, printed = fb._read_sep_aug_sale_columns(doc, "", {}, empty_line_item)
        self.assertEqual(len(items), 6)
        self.assertAlmostEqual(printed, sa_total, places=2)
        liq = items[1]
        self.assertEqual((liq["opening_qty"], liq["receipts_qty"], liq["sales_qty"], liq["closing_qty"]), (0.0, 10.0, 4.0, 6.0))
        self.assertEqual((liq["sales_value"], liq["closing_value"]), (271.0, 339.0))
        self.assertEqual(liq["extra"]["opening_value"], -7.0)
        self.assertEqual(liq["extra"]["aug_sale"], 5.0)
        cys = items[3]
        self.assertEqual((cys["extra"]["sales_return"], cys["sales_qty"], cys["extra"]["sep_sale"]), (1.0, 20.0, 26.0))

    def test_blank_cells_stay_blank(self):
        doc, _ = _pdf(ROWS)
        items, _ = fb._read_sep_aug_sale_columns(doc, "", {}, empty_line_item)
        eve = items[4]
        self.assertEqual((eve["receipts_qty"], eve["sales_qty"], eve["closing_qty"]), (0.0, 1.0, 4.0))

    def test_row_that_does_not_reconcile_is_refused(self):
        bad = list(ROWS)
        bad[3] = ("CYSTONE TAB", "60", ("41", "6557.00", "0", "0.00", "1", "20", "26", "12", "3655.00", "99", "3532.00", "0"))
        doc, _ = _pdf(bad)
        self.assertIsNone(fb._read_sep_aug_sale_columns(doc, "", {}, empty_line_item))

    def test_pdf_fallback_replaces_a_one_row_ocr_result(self):
        doc, _ = _pdf(ROWS)
        old_item = empty_line_item()
        old_item["product_name"] = "GODAM GALLI"
        result = {"line_items": [old_item], "totals": {}}
        out = fb.pdf_format_fallback(result, doc.tobytes(), "x.pdf")
        # the header gate needs the full printed header; this synthetic page prints it
        self.assertEqual(len(out["line_items"]), 6)
        self.assertEqual(out["totals"]["extra"]["extraction_method"], "pdf_sep_aug_sale_columns")

    def test_totals_that_disagree_leave_the_old_result(self):
        doc, _ = _pdf(ROWS, totals_sa_val=99999.0)
        old_item = empty_line_item()
        old_item["product_name"] = "GODAM GALLI"
        result = {"line_items": [old_item], "totals": {}}
        out = fb.pdf_format_fallback(result, doc.tobytes(), "x.pdf")
        self.assertEqual(len(out["line_items"]), 1)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for ZANDRA - Statement free-column landscape PDFs."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import fitz

from services.sales_statement_extractor import extract_sales_statement
from services.stock_header_resolver import normalize_header
from services.stock_native_tables import (
    _append_unlabelled_closing_value_header,
    _split_glued_header_text,
    _split_pack_fragment,
    resolver_ready,
)


def _build_zandra_two_page_pdf() -> bytes:
    """Build a synthetic 2-page landscape PDF mirroring ZANDRA layout.

    - Header row only on page 1 (`Rec.Qty`, `Rec.Free`, `Issue Qty`,
      `Issue Free`, `Sales Amount`, and an unlabelled 12th Closing Value col).
    - Page 2 continues directly with rows (no repeated header, no TOTAL row).
    - Includes `CYSTONE FORT` + `30;S`, negative `Issue Qty = -35`, and zero
      liquidation rows.
    """
    doc = fitz.open()
    page1_rows = [
        ("ARJUNA CAP", "60'S", "19", "60", "0", "8", "0", "71", "0", "87 days", "1950.01", "18471.36"),
        ("BONNISON DRO", "30ML", "101", "100", "0", "61", "1", "139", "0", "59 days", "4404.09", "10903.16"),
        ("BONNISON SYP", "100ML", "387", "280", "0", "110", "5", "552", "0", "101 days", "7315.51", "39324.48"),
        ("BRESOL SYRUP", "200ML.", "26", "112", "0", "36", "0", "102", "0", "111 days", "5782.3", "17554.2"),
        ("BRESOL-NS NA", "10ML", "24", "0", "0", "0", "0", "24", "0", "135 days", "0", "1440.72"),
        ("CYSTONE FORT", "30;S", "65", "0", "0", "2", "0", "63", "0", "473 days", "236.58", "8018.01"),
        ("CYSTONE TAB", "60'S", "279", "0", "0", "48", "0", "231", "0", "108 days", "8582.63", "44931.81"),
        ("EVECARE CAPS", "30'S", "87", "0", "0", "2", "0", "85", "0", "340 days", "373.25", "16500.19"),
        ("EVECARE SYP", "200ML", "42", "28", "0", "32", "1", "37", "0", "37 days", "5127.04", "6352.5"),
        ("GERIFORTE TA", "100'S", "50", "50", "0", "23", "0", "77", "0", "82 days", "2830.15", "10108.56"),
        ("HARIDRA CAPS", "60'S", "70", "0", "0", "22", "1", "47", "0", "108 days", "4474.74", "10950.84"),
    ]
    page2_rows = [
        ("HIOWNA VANILL", "200GM", "0", "0", "0", "0", "0", "0", "0", "", "0", "0"),
        ("KARELA CAP", "60'S", "56", "0", "0", "5", "0", "51", "0", "209 days", "1140.03", "12247.65"),
        ("LIV 52 DROP", "60ML", "100", "0", "0", "99", "1", "0", "0", "", "10792.97", "0"),
        ("SHUDDHA GUG", "60'S", "35", "0", "0", "-35", "0", "0", "0", "", "0", "0"),
    ]

    num_x1 = [None, None, 233.2, 294.9, 356.6, 418.4, 480.1, 541.8, 603.6, None, 727.0, 788.8]

    def _draw_row(page: fitz.Page, y: float, vals: tuple[str, ...]) -> None:
        page.insert_text((52.2, y), vals[0], fontsize=8.0, fontname="helv")
        page.insert_text((114.0, y), vals[1], fontsize=8.0, fontname="helv")
        for idx in range(2, 12):
            txt = vals[idx]
            if not txt:
                continue
            if idx == 9:
                page.insert_text((607.8, y), txt, fontsize=8.0, fontname="helv")
            else:
                tw = fitz.get_text_length(txt, fontname="helv", fontsize=8.0)
                page.insert_text((num_x1[idx] - tw, y), txt, fontsize=8.0, fontname="helv")

    p1 = doc.new_page(width=841, height=595)
    p1.insert_text((52.2, 64.0), "SRI DURGA ENTERPRISERS- BARGARH", fontsize=8.0, fontname="helv")
    p1.insert_text(
        (52.2, 76.8),
        "ZANDRA - Statement from 01/10/2026 to 31/10/2026",
        fontsize=8.0,
        fontname="helv",
    )
    hdrs = [
        (52.2, "Product Name"),
        (114.0, "Pack"),
        (175.7, "Opening"),
        (237.4, "Rec.Qty"),
        (299.2, "Rec.Free"),
        (360.9, "Issue Qty"),
        (422.6, "Issue Free"),
        (484.4, "Closing"),
        (546.1, "Shrt/Exp"),
        (607.8, "Liquidation"),
        (669.6, "Sales Amount"),
    ]
    for hx, htxt in hdrs:
        p1.insert_text((hx, 89.6), htxt, fontsize=8.0, fontname="helv")
    for r_i, row in enumerate(page1_rows):
        _draw_row(p1, 102.5 + r_i * 13.0, row)

    p2 = doc.new_page(width=841, height=595)
    for r_i, row in enumerate(page2_rows):
        _draw_row(p2, 64.0 + r_i * 13.0, row)

    return doc.tobytes()


class TestZandraStatementFreeColumnsPdf(unittest.TestCase):
    def test_rec_qty_rec_free_sales_amount_header_resolution(self):
        # Dotted movement headers must stay whole rather than splitting into Rec|.Qty.
        self.assertIsNone(_split_glued_header_text("Rec.Qty"))
        self.assertIsNone(_split_glued_header_text("Rec.Free"))
        self.assertTrue(_split_pack_fragment("30;S"))

        cells = [
            {"text": "Product Name", "x_center": 0.09, "col_index": 0},
            {"text": "Pack", "x_center": 0.14, "col_index": 1},
            {"text": "Opening", "x_center": 0.22, "col_index": 2},
            {"text": "Rec.Qty", "x_center": 0.30, "col_index": 3},
            {"text": "Rec.Free", "x_center": 0.37, "col_index": 4},
            {"text": "Issue Qty", "x_center": 0.45, "col_index": 5},
            {"text": "Issue Free", "x_center": 0.52, "col_index": 6},
            {"text": "Closing", "x_center": 0.59, "col_index": 7},
            {"text": "Shrt/Exp", "x_center": 0.67, "col_index": 8},
            {"text": "Liquidation", "x_center": 0.74, "col_index": 9},
            {"text": "Sales Amount", "x_center": 0.83, "col_index": 10},
            {"text": "Closing Value", "x_center": 0.92, "col_index": 11},
        ]
        resolved = resolver_ready(cells)
        by_hdr = {c["header_text"]: c["canonical"] for c in resolved["columns"]}
        self.assertEqual(by_hdr["Rec.Qty"], "purchase_qty")
        self.assertEqual(by_hdr["Rec.Free"], "free_in_qty")
        self.assertEqual(by_hdr["Issue Qty"], "sales_qty")
        self.assertEqual(by_hdr["Issue Free"], "free_out_qty")
        self.assertEqual(by_hdr["Sales Amount"], "sales_value")
        self.assertEqual(by_hdr["Closing Value"], "closing_value")
        self.assertEqual(normalize_header("Rec.Qty"), "rec qty")

    def test_unlabelled_trailing_guard_skips_remarks_text_column(self):
        hdrs = [
            {"text": "Product Name", "col_index": 0, "x_center": 0.10, "x0": 50.0, "x1": 110.0},
            {"text": "Opening", "col_index": 1, "x_center": 0.25, "x0": 180.0, "x1": 210.0},
            {"text": "Issue Qty", "col_index": 2, "x_center": 0.45, "x0": 360.0, "x1": 395.0},
            {"text": "Closing", "col_index": 3, "x_center": 0.60, "x0": 484.0, "x1": 512.0},
            {"text": "Sales Amount", "col_index": 4, "x_center": 0.83, "x0": 670.0, "x1": 720.0},
        ]
        rows = [
            [
                {"text": f"ITEM {i}", "x0": 50.0, "x1": 90.0, "x": 0.08},
                {"text": "10", "x0": 190.0, "x1": 205.0, "x": 0.23},
                {"text": "2", "x0": 370.0, "x1": 380.0, "x": 0.45},
                {"text": "8", "x0": 495.0, "x1": 505.0, "x": 0.60},
                {"text": "120.00", "x0": 690.0, "x1": 725.0, "x": 0.84},
                {"text": "HOLD" if i % 2 else "OK", "x0": 755.0, "x1": 780.0, "x": 0.91},
            ]
            for i in range(6)
        ]
        out = _append_unlabelled_closing_value_header(hdrs, rows, page=None, page_width=841.0)
        self.assertEqual(len(out), 5)

    def test_extracts_multipage_zandra_free_columns_metadata_and_validation(self):
        pdf_bytes = _build_zandra_two_page_pdf()
        with patch.dict(
            "os.environ",
            {
                "STOCK_PDF_WORDS_FREE_COLUMNS": "true",
                "STOCK_PDF_RESOLVED_MOVEMENT_COLUMNS": "true",
            },
            clear=False,
        ):
            res = extract_sales_statement(pdf_bytes, "zandra_test.pdf")

        self.assertEqual(res.get("stockist_name"), "SRI DURGA ENTERPRISERS- BARGARH")
        self.assertIsNone(res.get("stockist_address"))
        self.assertEqual(res.get("company_name"), "ZANDRA")
        self.assertEqual(res.get("report_title"), "ZANDRA - Statement")
        self.assertEqual(res.get("period_from"), "2026-10-01")
        self.assertEqual(res.get("period_to"), "2026-10-31")

        items = res.get("line_items") or []
        self.assertEqual(len(items), 15)

        tot = res.get("totals") or {}
        ex = tot.get("extra") or {}
        self.assertEqual(ex.get("extraction_method"), "pdf_words_free_columns")
        self.assertNotEqual(ex.get("total_row_source"), "lms_nearexp_money_footer")
        self.assertIsNone(ex.get("gemini_calls"))
        self.assertTrue(ex.get("no_opening_value"))
        self.assertTrue(ex.get("no_purchase_value"))

        fin = ex.get("financial_validation") or {}
        src = ex.get("source_reconciliation") or {}
        self.assertTrue(fin.get("is_valid"))
        self.assertTrue(fin.get("printed_footer_complete"))
        self.assertTrue(src.get("is_valid"))
        self.assertEqual(src.get("missing_footer_fields"), [])

        by_name = {it.get("product_name"): it for it in items}
        arjuna = by_name["ARJUNA CAP"]
        self.assertEqual(arjuna.get("packing"), "60'S")
        self.assertEqual(arjuna.get("opening_qty"), 19.0)
        self.assertEqual(arjuna.get("receipts_qty"), 60.0)
        self.assertEqual(arjuna["extra"].get("free_in_qty"), 0.0)
        self.assertEqual(arjuna.get("sales_qty"), 8.0)
        self.assertEqual(arjuna["extra"].get("free_out_qty"), 0.0)
        self.assertEqual(arjuna.get("closing_qty"), 71.0)
        self.assertEqual(arjuna.get("sales_value"), 1950.01)
        self.assertEqual(arjuna.get("closing_value"), 18471.36)

        bonni_dro = by_name["BONNISON DRO"]
        self.assertEqual(bonni_dro["extra"].get("free_out_qty"), 1.0)
        self.assertEqual(bonni_dro.get("closing_qty"), 139.0)

        cyst = by_name["CYSTONE FORT"]
        self.assertEqual(cyst.get("packing"), "30;S")
        self.assertEqual(cyst.get("sales_value"), 236.58)
        self.assertEqual(cyst.get("closing_value"), 8018.01)

        hiowna = by_name["HIOWNA VANILL"]
        self.assertEqual(hiowna.get("packing"), "200GM")
        self.assertEqual(hiowna.get("sales_value"), 0.0)
        self.assertEqual(hiowna.get("closing_value"), 0.0)

        liv = by_name["LIV 52 DROP"]
        self.assertEqual(liv.get("sales_qty"), 99.0)
        self.assertEqual(liv["extra"].get("free_out_qty"), 1.0)
        self.assertEqual(liv.get("sales_value"), 10792.97)
        self.assertEqual(liv.get("closing_value"), 0.0)

        shud = by_name["SHUDDHA GUG"]
        self.assertEqual(shud.get("sales_qty"), -35.0)
        self.assertEqual(shud.get("closing_qty"), 0.0)

        expected_sales_val = round(sum(float(it.get("sales_value") or 0.0) for it in items), 2)
        expected_cl_val = round(sum(float(it.get("closing_value") or 0.0) for it in items), 2)
        self.assertEqual(tot.get("sales_value"), expected_sales_val)
        self.assertEqual(tot.get("closing_value"), expected_cl_val)


if __name__ == "__main__":
    unittest.main()

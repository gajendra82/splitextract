"""Format-gated fixes from the Nov 2026 A/B pack (A01 ZL sheets, B01/B02 SSA, Medica)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

os.environ.setdefault("ENABLE_EXTRACTION_CACHE", "false")

from services.sales_statement_extractor import (  # noqa: E402
    _medica_word_y_tol,
    _medica_is_chrome_product_name,
    _parse_ssa_opening_receipt_issue_value,
    _ssa_ori_join_wrapped_rows,
    _zl_secondary_period_above_header,
    extract_sales_statement,
)
from services.stock_native_resolver import (  # noqa: E402
    _is_no_sales_column_zl_layout,
    repair_missing_closing_from_identity,
    repair_sparse_identity_failures,
)

HDR = (
    "STOCK & SALES ANALYSIS  (HIMALAYA) 01-11-2026 - 30-11-2026\n"
    "ITEM DESCRIPTION   OPENING   RECEIPT   ISSUE   CLOSING   DUMP\n"
    "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
)


def _zl_workbook(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    wb.save(path)
    try:
        return Path(path).read_bytes()
    finally:
        Path(path).unlink(missing_ok=True)


class ZlPrintedValuesReachThePortal(unittest.TestCase):
    """A01: Opening / Primary / Closing are sent as printed; sales stay null."""

    def _rows(self):
        header = [
            "Customer_name", "Material_code", "Material_name", "Mrp",
            "Secondaryrate", "Opening_bal_qty", "Primary_qty", "Closing_bal_qty",
            "Year", "Month", "Division", "Customer_code",
        ]
        rows = [header]
        # Closing 0 with opening 50 (sold out), and closing == primary.
        data = [("A", 50, 0, 0), ("B", 20, 24, 24), ("C", 400, -1, 350)]
        for i in range(12):
            data.append((f"P{i}", 10 + i, 0, 5))
        for k, (n, o, p, c) in enumerate(data):
            rows.append(["SHOP", f"70{k:05d}", n, "100", 70.5, str(o), f"{p:.2f}", str(c),
                         "2026", "11", "ZI", "0000700001"])
        return rows, data

    def test_raw_columns_and_null_sales(self):
        rows, data = self._rows()
        result = extract_sales_statement(_zl_workbook(rows), "x.xlsx")
        items = result["line_items"]
        self.assertEqual(len(items), len(data))
        for it, (_n, o, p, c) in zip(items, data):
            self.assertEqual(it["opening_qty"], float(o))
            self.assertEqual(it["receipts_qty"], float(p))
            self.assertEqual(it["closing_qty"], float(c))
            self.assertIsNone(it["sales_qty"])
            self.assertIsNone(it["sales_value"])
        self.assertTrue(
            any(c.get("source") == "zl_opening_primary_missing_sales"
                for c in items[0]["extra"].get("candidates", []))
        )

    def test_gate_matches_only_zl_layout(self):
        self.assertTrue(_is_no_sales_column_zl_layout({"layout": "zl_opening_primary_closing"}))
        self.assertTrue(_is_no_sales_column_zl_layout({"extraction_method": "zl_secondary_xlsx"}))
        self.assertFalse(_is_no_sales_column_zl_layout({"extraction_method": "marg_erp_xls_receive_issue_value"}))
        self.assertFalse(_is_no_sales_column_zl_layout(None))

    def test_repairs_skip_zl_but_run_elsewhere(self):
        def make(layout):
            items = [
                {"opening_qty": 10.0, "receipts_qty": 0.0, "sales_qty": 0.0,
                 "closing_qty": 0.0, "extra": {}}
                for _ in range(10)
            ]
            return {"line_items": items, "totals": {"extra": {
                "layout": layout, "stock_reconciliation_pass_count": 20,
                "stock_reconciliation_fail_count": 0}}}

        zl = make("zl_opening_primary_closing")
        repair_missing_closing_from_identity(zl)
        repair_sparse_identity_failures(zl)
        self.assertTrue(all(i["closing_qty"] == 0.0 and i["receipts_qty"] == 0.0
                            for i in zl["line_items"]))

    def test_variant_two_period_label(self):
        for label in ("NOV.2026", "Nov26", "Nov.2026"):
            pf, pt = _zl_secondary_period_above_header([["KMS", None, label, None], ["ROPAR"]])
            self.assertEqual((pf, pt), ("2026-11-01", "2026-11-30"), label)
        self.assertEqual(_zl_secondary_period_above_header([["KMS", None, None]]), (None, None))


class SsaOpeningReceiptIssueVariants(unittest.TestCase):
    def _row(self, name, o, ov, r, rv, s, sv, c, cv, d="0", tail=""):
        return f"{name:<30} {o} {ov} {r} {rv} {s} {sv} {c} {cv} {d} {tail}".rstrip()

    def test_n_colon_zero_quantities(self):
        lines = [
            self._row("CONFIDO*TAB   1", "5:0", "846.00", "-", "0.00", "3:0", "555.42", "2:0", "338.40", "-"),
            self._row("LIV 52 SYP   100ML", "212", "20479.20", "-", "0.00", "152", "13157.15", "60", "5796.00", "2"),
            "  TOTAL   217  21325.20  0  0.00  155  13712.57  62  6134.40  0",
        ]
        res = _parse_ssa_opening_receipt_issue_value(HDR + "\n".join(lines) + "\n", "x.pdf", "pdf")
        names = [i["product_name"] for i in res["line_items"]]
        self.assertEqual(len(names), 2, names)
        first = res["line_items"][0]
        self.assertEqual((first["opening_qty"], first["sales_qty"], first["closing_qty"]), (5.0, 3.0, 2.0))

    def test_value_only_grand_total_beats_division_subtotal(self):
        body = [
            "HIMALAYA ZEUS",
            self._row("HIORA PASTE 100 G   1 PH", "16", "1843.13", "25", "2879.89", "24", "2781.33", "17", "1958.33", "1"),
            self._row("HIORA K WASH   1 PH", "9", "907.25", "0", "0.00", "0", "0.00", "9", "907.25", "9"),
            "  TOTAL                    25   2750.38   25  2879.89   24  2781.33   26  2865.58   0",
            "HIMALAYA DRUG",
            self._row("LIV 52 500ml   1 PH", "46", "6457.18", "0", "0.00", "22", "3207.73", "24", "3368.96", "0"),
            "  TOTAL                    46   6457.18   0  0.00   22  3207.73   24  3368.96   0",
            "TOTAL                       9207.56   2879.89   5989.06   6234.54",
        ]
        res = _parse_ssa_opening_receipt_issue_value(HDR + "\n".join(body) + "\n", "x.pdf", "pdf")
        self.assertEqual(res["totals"]["sales_value"], 5989.06)
        self.assertEqual(res["totals"]["extra"]["total_row_source"], "ssa_ori_value_only_grand_total")

    def test_wrapped_batch_rows_join_one_row_per_batch(self):
        text = (
            HDR
            + "ASHWAGANDHA TAB 60S                           PCS\n"
            + "                   0412         3/29 :       53    10499.30        -        0.00        2     396.20      51    10103.10    51  3/29\n"
            + "                   0413         9/29 :       10     1000.00        -        0.00        -        0.00      10     1000.00    10  9/29\n"
            + "GASEX SYP 200NL                               BOLT\n"
            + "                                7/17 :        -        0.00        -        0.00       -        0.00       -        0.00     -  7/17\n"
            + "                   946          9/23 :        4      400.00        -        0.00        1      100.00       3      300.00     3  9/23\n"
        )
        joined = _ssa_ori_join_wrapped_rows(text)
        self.assertEqual(sum(1 for ln in joined.splitlines() if ln.startswith("ASHWAGANDHA TAB 60S")), 2)
        self.assertEqual(sum(1 for ln in joined.splitlines() if ln.startswith("GASEX SYP 200NL")), 2)
        res = _parse_ssa_opening_receipt_issue_value(joined, "x.pdf", "pdf")
        self.assertEqual(sum(i["sales_qty"] for i in res["line_items"]), 3.0)

    def test_single_line_rows_are_not_touched(self):
        text = HDR + self._row("ABANA TAB   1X60", "85", "14247.70", "-", "0.00", "-", "0.00", "85", "14247.70", "85") + "\n"
        self.assertEqual(_ssa_ori_join_wrapped_rows(text), text)

    def test_no_dump_variant_with_mexp(self):
        hdr = (
            "STOCK & SALES ANALYSIS  (HIMALAYA(ZEAL)) 01-11-2026 - 27-11-2026\n"
            "ITEM DESCRIPTION   OPENING   RECEIPT   ISSUE   CLOSING\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE M.EXP\n"
        )
        rows = []
        for i in range(6):
            rows.append(f"PRODUCT {i}   1*60     {60 + i}   {6000 + i}.50    -   0.00    {i}    {i * 100}.25    {60 + i - i}   {6000 + i}.50 12/27")
        rows.append("  TOTAL    400   40000.00   0   0.00   15   1500.75   385   38500.00")
        res = _parse_ssa_opening_receipt_issue_value(hdr + "\n".join(rows) + "\n", "x.pdf", "pdf")
        self.assertEqual(len(res["line_items"]), 6)
        self.assertEqual(res["line_items"][3]["sales_qty"], 3.0)
        self.assertNotIn("dump_qty", res["line_items"][3]["extra"])
        self.assertEqual(res["totals"]["sales_value"], 1500.75)


class MedicaRowBand(unittest.TestCase):
    def test_short_text_pdf_keeps_tight_row_band(self):
        # PDF words: 10 pt high, rows 12 pt apart, first 40 words reach y >= 200.
        words = [(23.0, 10.0 + 12 * i, 60.0, 19.0 + 12 * i, "W", 0, 0, 0) for i in range(30)]
        self.assertEqual(_medica_word_y_tol(words), 2.4)

    def test_phone_ocr_pixels_keep_wide_band(self):
        words = [(23.0, 10.0 + 60 * i, 200.0, 50.0 + 60 * i, "W", 0, 0, 0) for i in range(30)]
        self.assertEqual(_medica_word_y_tol(words), 16.0)

    def test_page_continuation_footer_is_chrome(self):
        self.assertTrue(_medica_is_chrome_product_name("Continuted To PageNo...2"))
        self.assertFalse(_medica_is_chrome_product_name("CYSTONE TAB"))


if __name__ == "__main__":
    unittest.main()


class MedicaPhoneKeepsWideBand(unittest.TestCase):
    def test_tall_image_with_small_text_keeps_wide_band(self):
        # Photo coordinates run past 900 px even when the OCR boxes are short.
        words = [(23.0, 10.0 + 40 * i, 90.0, 22.0 + 40 * i, "W", 0, 0, 0) for i in range(30)]
        self.assertEqual(_medica_word_y_tol(words), 16.0)

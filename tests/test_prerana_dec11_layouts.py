"""Printed-column layouts from prerana-vodo 4a7c093.

Four-qty company stock, opening/closing stock balance, and note-ledger rows.
Identity math is not written into sales. The M.EXP zero-sale helper is tested
without a live Gemini call.
"""

from __future__ import annotations

import unittest

import fitz

from services.sales_statement_extractor import (
    _parse_opening_closing_stock_balance_text,
    _parse_pks_company_stock_statement,
    _ssa_mexp_reread_zero_sale,
)
from services.stock_native_resolver import build_line_items_from_tokens


_OCSB_TEXT = """ Page No.  1
GARG MEDICAL AGENCY
Opening and Closing Stock Balance
Date   From: 01/10/2026  To :  31/10/2026
Sl.No. Product Name        Pack  Opn. Value    Pur. Pur. Value     Sale Value    Bal. Value    Expiry
                                 Qty.  Rs.     Qty. Deal  Rs.      Qty.  Rs.     Qty.  Rs.
1      ABANA TAB           30 S  0    0.00     6    0    950.00    5    791.66   1    158.34   04/28
2      CONFIDO TAB         60 S  30   5223.77  0    0    0.00      10   1741.26  20   3482.51  06/29
3      LIV 52 SYP SF 100ML 100ML 5    498.08   0    0    0.00      0    0.00     5    498.08   03/26
Grand Total                35   5721.85 6    0    950.00     15   2532.92  26   4138.93
"""

COLUMNS = [
    {"col_index": 0, "canonical": "product_name", "header_text": "ITEM DESCRIPTION"},
    {"col_index": 1, "canonical": "opening_qty", "header_text": "OPENING"},
    {"col_index": 2, "canonical": "receipts_qty", "header_text": "RECEIPT"},
    {"col_index": 3, "canonical": "sales_qty", "header_text": "ISSUE"},
    {"col_index": 4, "canonical": "closing_qty", "header_text": "CLOSING"},
]


def _row(*cells):
    return [{"text": str(c), "col_index": i} for i, c in enumerate(cells)]


class OpeningClosingStockBalanceTests(unittest.TestCase):
    def test_printed_sale_and_balance_columns(self):
        parsed = _parse_opening_closing_stock_balance_text(_OCSB_TEXT, "balance.pdf")
        self.assertIsNotNone(parsed)
        items = parsed["line_items"]
        self.assertEqual([i["sales_qty"] for i in items], [5.0, 10.0, 0.0])
        self.assertEqual([i["sales_value"] for i in items], [791.66, 1741.26, 0.0])
        self.assertEqual([i["closing_qty"] for i in items], [1.0, 20.0, 5.0])
        self.assertEqual([i["opening_qty"] for i in items], [0.0, 30.0, 5.0])
        self.assertEqual([i["purchase_qty"] for i in items], [6.0, 0.0, 0.0])
        self.assertEqual(parsed["totals"]["sales_value"], 2532.92)
        self.assertEqual(parsed["totals"]["extra"]["printed_totals"]["sales_qty"], 15.0)
        self.assertTrue(parsed["totals"]["extra"]["printed_values_authoritative"])
        self.assertNotIn("purchase_free_qty", items[0]["extra"])

    def test_other_layouts_are_not_claimed(self):
        self.assertIsNone(
            _parse_opening_closing_stock_balance_text(
                "STOCK & SALES ANALYSIS\nITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING",
                "x.pdf",
            )
        )


class PksCompanyFourQtyTests(unittest.TestCase):
    def test_printed_sales_not_replaced_by_identity_or_phone(self):
        lines = [
            "Stock Statement for Company: HIMALAYA ZANDRA",
            "( From 01/10/26 to 31/10/26 )",
            "Product Name unit Opening Purchase Sales Closing Company",
            "Stock (-Return) (-Return) Stock",
            "ARJUNA TAB 1X60 44 -- 12 32 HIM-Z",
            "LIV 52 DS SYP-200ML 1X200M -15 735 108 612 HIM-Z",
            "LUKOL TAB 1X60 -4 100 88 8 HIM-Z",
            "BRESOL TAB 1X60 10 -- -- 10 HIM-Z",
            "Total Amount : 352018 337416 172481 Stock Value:Rs. 5,23,935.87",
            "Total Quantity : 35 835 208 662 Stock Qt.: 662",
            "[ Software by: PKS Data, Tel: 876-5005-111, 222]",
        ]
        doc = fitz.open()
        page = doc.new_page()
        for n, ln in enumerate(lines):
            page.insert_text((20, 40 + 14 * n), ln, fontsize=8)
        parsed = _parse_pks_company_stock_statement(doc, "four.pdf")
        self.assertIsNotNone(parsed)
        items = parsed["line_items"]
        self.assertEqual(len(items), 4)
        self.assertEqual(sum(i["sales_qty"] for i in items), 208)
        self.assertEqual(items[0]["sales_qty"], 12.0)
        self.assertEqual(items[0]["opening_qty"], 44.0)
        self.assertEqual(items[0]["closing_qty"], 32.0)
        self.assertEqual(items[0]["packing"], "1X60")
        self.assertIsNone(items[0]["sales_value"])
        self.assertEqual(items[1]["opening_qty"], -15.0)
        self.assertEqual(items[1]["sales_qty"], 108.0)
        self.assertEqual(parsed["totals"]["sales_qty"], 208)
        self.assertEqual(parsed["totals"]["sales_value"], 172481)
        self.assertEqual(parsed["totals"]["closing_value"], 523935.87)
        self.assertEqual(
            parsed["totals"]["extra"]["layout"],
            "product_unit_open_pur_sale_close_company_footer_amount",
        )
        names = " ".join(i["product_name"] for i in items)
        self.assertNotIn("5005", names)
        self.assertNotIn("876", names)


class NoteLedgerUnderGridTests(unittest.TestCase):
    def test_note_row_skipped_and_product_kept(self):
        rows = [
            _row("LIV 52 DS TAB", 248, "-", 49, 199),
            _row("HIMALAYA WELLNESS COMPANY *DNB00043 03-02-2025 60795.00"),
            _row("GASEX SYP", 10, 2, 3, 9),
        ]
        items = build_line_items_from_tokens(COLUMNS, rows)
        names = [i["product_name"] for i in items]
        self.assertEqual(names, ["LIV 52 DS TAB", "GASEX SYP"])
        self.assertEqual(items[0]["sales_qty"], 49.0)
        self.assertNotEqual(items[0]["sales_qty"], 60795.0)


class SsaMexpZeroSaleRereadTests(unittest.TestCase):
    def _rows(self, sales):
        return {
            "line_items": [
                {"opening_qty": 10, "sales_qty": sales} for _ in range(6)
            ]
        }

    def test_zero_sale_read_is_replaced_only_when_reread_has_sales(self):
        import services.sales_statement_extractor as mod

        fake = {"line_items": [{"sales_qty": 5}]}
        orig = mod._extract_ssa_mexp_photo
        mod._extract_ssa_mexp_photo = lambda *a, **k: fake
        try:
            self.assertIs(
                _ssa_mexp_reread_zero_sale(self._rows(0), b"", "x.jpg", "jpg"),
                fake,
            )
            self.assertIsNone(
                _ssa_mexp_reread_zero_sale(self._rows(3), b"", "x.jpg", "jpg")
            )
        finally:
            mod._extract_ssa_mexp_photo = orig

    def test_reread_without_sales_is_ignored(self):
        import services.sales_statement_extractor as mod

        orig = mod._extract_ssa_mexp_photo
        mod._extract_ssa_mexp_photo = lambda *a, **k: {
            "line_items": [{"sales_qty": 0}]
        }
        try:
            self.assertIsNone(
                _ssa_mexp_reread_zero_sale(self._rows(0), b"", "x.jpg", "jpg")
            )
        finally:
            mod._extract_ssa_mexp_photo = orig


class MexpZeroSaleLiveGuardTests(unittest.TestCase):
    def _rows(self, sales, source=None, calls=0):
        extra = {}
        if source:
            extra["field_source"] = {"sales_qty": source}
        return {
            "line_items": [
                {"opening_qty": 10, "sales_qty": sales, "extra": dict(extra)}
                for _ in range(6)
            ],
            "totals": {"extra": {"gemini_calls": calls}},
        }

    def test_block_reasons_cover_printed_zero_budget_and_bands(self):
        from services.sales_statement_extractor import (
            _ssa_mexp_zero_sale_live_block_reason,
        )

        reason = _ssa_mexp_zero_sale_live_block_reason
        self.assertEqual(reason(self._rows(0, source="printed")), "printed_zero_sales")
        self.assertEqual(reason(self._rows(4)), "sales_present")
        self.assertEqual(reason(self._rows(0, calls=2)), "gemini_budget_exhausted")
        self.assertEqual(reason(self._rows(0, calls=0)), "band_reader_unbounded")

    def test_portrait_flag_stays_off_on_the_live_reader(self):
        import inspect

        from services.sales_statement_extractor import (
            _extract_ssa_mexp_photo,
            _ssa_mexp_photo_upright,
        )

        self.assertFalse(
            inspect.signature(_ssa_mexp_photo_upright).parameters["allow_portrait"].default
        )
        self.assertFalse(
            inspect.signature(_extract_ssa_mexp_photo).parameters["allow_portrait"].default
        )


class ObPrimaryCbPrintedTests(unittest.TestCase):
    def test_header_strength(self):
        from services.sales_statement_extractor import _ob_primary_cb_header_hits

        strong = (
            "Secondary Rate  Mat Name  Customer Code  Ob (Qty)  Cb (Qty)  Secondary Qty"
        )
        self.assertGreaterEqual(_ob_primary_cb_header_hits(strong), 4)
        self.assertLess(_ob_primary_cb_header_hits("Secondary Rate"), 4)
        self.assertEqual(_ob_primary_cb_header_hits("2024 10 ZA 1234567890"), 0)

    def test_printed_qty_kept_and_identity_is_candidate_only(self):
        from services.sales_statement_extractor import _map_ob_primary_cb_rows

        rows = [
            {
                "mat_name": "ABANA TAB",
                "ob": 10,
                "primary": 5,
                "cb": 12,
                "secondary_qty": 3,
                "secondary_value": 300,
                "secondary_rate": 100,
            },
            {
                "mat_name": "LIV 52",
                "ob": 8,
                "primary": 0,
                "cb": 8,
                "secondary_qty": None,
                "secondary_value": None,
                "secondary_rate": 40,
            },
            {
                "mat_name": "CONFIDO",
                "ob": 4,
                "primary": 1,
                "cb": 2,
                "secondary_qty": 9,
                "secondary_value": 100,
                "secondary_rate": 50,
            },
        ]
        parsed = _map_ob_primary_cb_rows(rows, "t.jpg", "jpg")
        abana, liv, confido = parsed["line_items"]
        self.assertEqual(abana["sales_qty"], 3.0)
        self.assertEqual(abana["opening_qty"], 10.0)
        self.assertEqual(abana["closing_qty"], 12.0)
        self.assertEqual(abana["sales_value"], 300.0)
        self.assertIsNone(liv["sales_qty"])
        self.assertEqual(liv["opening_qty"], 8.0)
        self.assertEqual(liv["closing_qty"], 8.0)
        liv_cand = [
            c
            for c in liv["extra"]["candidates"]
            if c["source"] == "ob_primary_cb_identity"
        ]
        self.assertEqual(liv_cand[0]["fields"]["sales_qty"], 0.0)
        self.assertEqual(confido["sales_qty"], 9.0)
        self.assertEqual(confido["sales_value"], 100.0)
        self.assertEqual(confido["extra"]["rate_value_gap"]["applied"], False)
        self.assertEqual(
            confido["extra"]["rate_value_gap"]["calculated_sales_value"], 450.0
        )

    def test_column_slide_is_not_applied(self):
        from services.sales_statement_extractor import _map_ob_primary_cb_rows

        rows = [
            {
                "mat_name": "A TAB",
                "ob": 1,
                "primary": 2,
                "cb": 5,
                "secondary_qty": 5,
                "secondary_value": 50,
                "secondary_rate": 10,
            },
            {
                "mat_name": "B TAB",
                "ob": 3,
                "primary": 4,
                "cb": 6,
                "secondary_qty": 6,
                "secondary_value": 60,
                "secondary_rate": 10,
            },
            {
                "mat_name": "C TAB",
                "ob": 7,
                "primary": 1,
                "cb": 8,
                "secondary_qty": 8,
                "secondary_value": 80,
                "secondary_rate": 10,
            },
        ]
        parsed = _map_ob_primary_cb_rows(rows, "t.jpg", "jpg")
        self.assertEqual(parsed["line_items"][0]["opening_qty"], 1.0)
        self.assertEqual(parsed["line_items"][0]["receipts_qty"], 2.0)
        self.assertEqual(parsed["line_items"][0]["closing_qty"], 5.0)
        self.assertEqual(parsed["line_items"][0]["sales_qty"], 5.0)
        slide = parsed["totals"]["extra"]["column_slide_candidate"]
        self.assertEqual(slide["applied"], False)
        self.assertEqual(slide["rows"], 3)

    def test_partial_header_and_spent_budget_do_not_call_gemini(self):
        from unittest.mock import patch

        from services.sales_statement_extractor import _extract_ob_primary_cb_photo

        def _boom(*_a, **_k):
            raise AssertionError("gemini called")

        with patch(
            "services.sales_statement_extractor._ob_primary_cb_header_ocr",
            return_value="Secondary Rate",
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            _boom,
        ):
            self.assertIsNone(_extract_ob_primary_cb_photo(b"x", "t.jpg", "jpg"))

        with patch(
            "services.sales_statement_extractor._ob_primary_cb_header_ocr",
            return_value=(
                "Secondary Rate Mat Name Customer Code Ob (Qty) Cb Qty Secondary Value"
            ),
        ), patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=2,
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            _boom,
        ):
            self.assertIsNone(_extract_ob_primary_cb_photo(b"x", "t.jpg", "jpg"))


class MargOthersOutAndRateFooterTests(unittest.TestCase):
    def _parse(self, body: str):
        from services.sales_statement_extractor import (
            _parse_marg_sale_purchase_analysis_text,
        )

        header = (
            "STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS) 01-10-2026 - 31-10-2026\n"
            "-------------------------------------------------------------------\n"
            "ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING\n"
            "                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK    RATE\n"
            "-------------------------------------------------------------------\n"
        )
        return _parse_marg_sale_purchase_analysis_text(header + body, "x.pdf", "pdf")

    def test_others_out_stays_separate_and_is_only_a_candidate(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        0        0        4       11   100.00\n"
            "BONNISAN SYP                   200ML              6        0        0        0        6        0        0        5        1    50.00\n"
            "Total Quantity                                   16        5        0        0       21        0        0        9       12\n"
        )
        abana = parsed["line_items"][0]
        self.assertEqual(abana["sales_qty"], 0.0)
        self.assertEqual(abana["others_out_qty"], 4.0)
        self.assertEqual(abana["sales_value"], 0.0)
        cand = [
            c
            for c in abana["extra"]["candidates"]
            if c["source"] == "marg_others_out_as_sales"
        ]
        self.assertEqual(cand[0]["fields"]["sales_qty"], 4.0)
        note = parsed["totals"]["extra"]["others_out_sales_candidate"]
        self.assertEqual(note["written_to_sales_qty"], False)
        self.assertNotIn("sales_from_others_out", parsed["totals"]["extra"])

    def test_real_sales_column_has_no_others_candidate(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        3        0        1       11   100.00\n"
            "Total Quantity                                   10        5        0        0       15        3        0        1       11\n"
        )
        item = parsed["line_items"][0]
        self.assertEqual(item["sales_qty"], 3.0)
        self.assertEqual(item["others_out_qty"], 1.0)
        self.assertEqual(item["sales_value"], 300.0)
        self.assertNotIn("others_out_sales_candidate", parsed["totals"]["extra"])

    def test_rate_footer_mismatch_keeps_both_numbers(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        5        0        0       10   100.00\n"
            "  Quantity                                       10        5        0        0       15        5        0        0       10\n"
            "  Value in Rs.                                 1000      500        0        0     1500      400        0        0     1000\n"
        )
        item = parsed["line_items"][0]
        self.assertEqual(item["sales_qty"], 5.0)
        self.assertEqual(item["extra"]["rate"], 100.0)
        self.assertEqual(item["sales_value"], 500.0)
        self.assertEqual(parsed["totals"]["sales_value"], 400.0)
        recon = parsed["totals"]["extra"]["rate_footer_reconciliation"]
        self.assertEqual(recon["status"], "unresolved")
        self.assertEqual(recon["line_sales_value_calculated"], 500.0)
        self.assertEqual(recon["footer_sales_value_printed"], 400.0)
        self.assertEqual(recon["line_value_source"], "qty_times_printed_rate")
        self.assertEqual(recon["footer_source"], "printed")

    def test_rate_footer_match_is_marked_without_rewriting(self):
        parsed = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        4        0        0       11   100.00\n"
            "  Quantity                                       10        5        0        0       15        4        0        0       11\n"
            "  Value in Rs.                                 1000      500        0        0     1500      400        0        0     1100\n"
        )
        item = parsed["line_items"][0]
        self.assertEqual(item["sales_qty"], 4.0)
        self.assertEqual(item["sales_value"], 400.0)
        self.assertEqual(parsed["totals"]["sales_value"], 400.0)
        recon = parsed["totals"]["extra"]["rate_footer_reconciliation"]
        self.assertEqual(recon["status"], "match")
        self.assertEqual(recon["difference"], 0.0)

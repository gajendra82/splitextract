"""Regression tests for mobile WPS Stock And Sales barcode screenshots.

Covers all issues observed on Barcode|Name|Pack|Opening|Purchase|Sale|Closing|
Pur Value|Sale Value|Closing Value mobile screenshots:
1. Routing past SSA_DUMP / OP_STK_RCPTS directly to VISION_TABLE even when the
   dark table header fill drops out in Tesseract OCR and the bottom worksheet
   tab reads ``Stock and Sale Analysis``.
2. Sibling disambiguation in ``merge_reread`` via ``(product_code, name)`` and
   ``(name, packing)`` so crop rereads like ``03080 CLARINA ANT 1X30G`` merge
   cleanly instead of colliding with ``03046 CLARINA ANT 1X60M``.
3. Alpha-month statement period parsing (``01-Oct-26 TO: 31-Oct-26``) and
   ``Stock And Sales`` report_title enrichment/fallback without period leakage.
4. Clearing stray 1-2 digit Excel/WPS row-margin numbers (``16``) from Barcode.
5. Peeling trailing clipped ``1X..`` pack tokens (``1X60 T``, ``1X50 M``,
   ``1X30 N``, ``1X60M``, ``1X10M``, ``1×100)``, ``(V1X400)``, ``1X200)``).
6. Demoting a bottom-clipped ``Total Value (...)`` row (``y_center >= 0.88``) that
   strictly under-reads complete, reconciled line sums while stamping
   ``no_opening_value=True`` when product rows have no Opening Value column.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _enrich_stock_statement_header_from_ocr,
    _main_stock_peel_pack_into_field,
    _peek_suggests_ssa_qty_value,
    _ssa_dump_phone_photo_candidate,
    _ssa_oric_peel_trailing_pack,
    _text_looks_like_barcode_stock_and_sales_screenshot,
)
from services.stock_reconciliation import apply_stock_reconciliation
from services.stock_vision_table import (
    _clear_stray_margin_row_codes,
    _stamp_vision_result,
    merge_reread,
)


WPS_UNREAD_HEADER_OCR = """
Home View Data Insert Review WPS AI
A B C D E F G H I J K L
SOUTH DELHI DISTRIBUTORS
ROP. NO. 189, LOWER GROUND FLOOR, KHANPUR, NEW DELHI-11006
Stock And Sales
FROM: 01-Oct-26 TO: 31-Oct-26
E
03056 ABANA TAB. |1X60' 0 0 0 0 0.00 0.00 0.00
03080 CLARINA ANT 1X30G 2 0 2 0 0.00 277.93 0.00
03046 CLARINA ANT 1X60M 3 0 1 2 0.00 115.94 194.74
03005 CONFIDO TAB 1X60' 34 500 523 11 81809.25 86859.15 1624.89
Tatal Valiie (AN) 450001.50 712015.01 245125.20
Stock and Sale Analysis
"""

BARCODE_COLS = [
    {"col_index": 0, "header_text": "Barcode", "canonical": "product_code", "is_value": False},
    {"col_index": 1, "header_text": "Name", "canonical": "product_name", "is_value": False},
    {"col_index": 2, "header_text": "Pack", "canonical": "pack", "is_value": False},
    {"col_index": 3, "header_text": "Opening", "canonical": "opening_qty", "is_value": False},
    {"col_index": 4, "header_text": "Purchase", "canonical": "purchase_qty", "is_value": False},
    {"col_index": 5, "header_text": "Sale", "canonical": "sales_qty", "is_value": False},
    {"col_index": 6, "header_text": "Closing", "canonical": "closing_qty", "is_value": False},
    {"col_index": 7, "header_text": "Pur Value", "canonical": "purchase_value", "is_value": True},
    {"col_index": 8, "header_text": "Sale Value", "canonical": "sales_value", "is_value": True},
    {"col_index": 9, "header_text": "Closing Value", "canonical": "closing_value", "is_value": True},
]


def _make_item(
    idx: int,
    *,
    code: str | None,
    name: str,
    pack: str | None,
    opening: float,
    purchase: float,
    sales: float,
    closing: float,
    pur_val: float,
    sale_val: float,
    close_val: float,
):
    return {
        "product_code": code,
        "product_name": name,
        "packing": pack,
        "opening_qty": opening,
        "receipts_qty": purchase,
        "purchase_qty": purchase,
        "sales_qty": sales,
        "closing_qty": closing,
        "sales_value": sale_val,
        "closing_value": close_val,
        "extra": {
            "purchase_value": pur_val,
            "receipts_value": pur_val,
            "vision_row_index": idx,
            "field_source": {
                "product_code": "printed" if code else "missing",
                "product_name": "printed",
                "pack": "printed" if pack else "missing",
                "opening_qty": "printed",
                "purchase_qty": "printed",
                "sales_qty": "printed",
                "closing_qty": "printed",
                "purchase_value": "printed",
                "sales_value": "printed",
                "closing_value": "printed",
            },
        },
    }


class BarcodeStockAndSalesScreenshotTests(unittest.TestCase):
    def test_routing_detector_claims_wps_barcode_grid_and_blocks_ssa(self):
        self.assertTrue(_text_looks_like_barcode_stock_and_sales_screenshot(WPS_UNREAD_HEADER_OCR))
        self.assertFalse(_peek_suggests_ssa_qty_value(WPS_UNREAD_HEADER_OCR))
        self.assertFalse(_ssa_dump_phone_photo_candidate(b"stub", WPS_UNREAD_HEADER_OCR))

        readable_hdr = (
            "Barcode | Name | Pack | Opening | Purchase | Sale | Closing | "
            "Pur Value | Sale Value | Closing Value\n"
            "03056 ABANA TAB. 1X60'S 0 0 0 0 0.00 0.00 0.00\n"
        )
        self.assertTrue(_text_looks_like_barcode_stock_and_sales_screenshot(readable_hdr))

    def test_routing_detector_never_steals_real_ssa_or_statement(self):
        real_ssa = (
            "RAMCO PHARMA\nSTOCK & SALES ANALYSIS\n"
            "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING DUMP\n"
            "03056 ABANA 1X60 10 0.00 2 0.00 1 0.00 9 0.00\n"
        )
        self.assertFalse(_text_looks_like_barcode_stock_and_sales_screenshot(real_ssa))
        self.assertTrue(_peek_suggests_ssa_qty_value(real_ssa))

        statement_ocr = (
            "ABC DISTRIBUTORS\nStock & Sales Statement\n"
            "PRODUCT DESCRIPTION OPENING RECEIVE ISSUE CLOSING\n"
            "03056 ABANA TAB 1X60 0 0 0 0 0.00 0.00\n"
        )
        self.assertFalse(_text_looks_like_barcode_stock_and_sales_screenshot(statement_ocr))

        op_pur_gd = (
            "SUSHRUT AYURVED NIKETAN\nStock and Sale\n"
            "FROM: 01-Oct-26 TO: 31-Oct-26\n"
            "Product Pack Op Pur Gd.In Tot In Sale Gd.Out Closing\n"
            "03056 ABANA 1X60 10 0 0 10 2 0 8 100.00 200.00\n"
        )
        self.assertFalse(_text_looks_like_barcode_stock_and_sales_screenshot(op_pur_gd))

    def test_peels_edge_clipped_1x_packs_cleanly(self):
        cases = [
            ("AMALAKI TAE1X60 T", ("AMALAKI TAE", "1X60 T")),
            ("ANTI HAIR LO 1X50 M", ("ANTI HAIR LO", "1X50 M")),
            ("BLEMINOR A 1X30 N", ("BLEMINOR A", "1X30 N")),
            ("CLARINA ANT1X60M", ("CLARINA ANT", "1X60M")),
            ("HAIR ZONE S 1X60M", ("HAIR ZONE S", "1X60M")),
            ("OPTHACARE 1X10M", ("OPTHACARE", "1X10M")),
            ("ORO TORAL 1\u00d7100)", ("ORO TORAL", "1X100")),
            ("QUISTA DN (V1X400)", ("QUISTA DN (V", "1X400")),
            ("TRIPHLA SYP 1X200)", ("TRIPHLA SYP", "1X200")),
            # STOCK & SALES ANALYSIS ORIC: GASEX TABLET 100TB (TB = tablet pack).
            ("GASEX TABLET 100TB", ("GASEX TABLET", "100TB")),
            ("KOFLET SYRUP 100ML", ("KOFLET SYRUP", "100ML")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_ssa_oric_peel_trailing_pack(raw), expected)

        already = _make_item(
            1,
            code="03056",
            name="ABANA TAB.",
            pack="1X60'S",
            opening=0,
            purchase=0,
            sales=0,
            closing=0,
            pur_val=0,
            sale_val=0,
            close_val=0,
        )
        _main_stock_peel_pack_into_field(already)
        self.assertEqual(already["product_name"], "ABANA TAB.")
        self.assertEqual(already["packing"], "1X60'S")

    def test_merge_reread_disambiguates_clarina_siblings_by_code_and_pack(self):
        first_items = [
            _make_item(
                6,
                code="03080",
                name="CLARINA ANT",
                pack="1X30G",
                opening=0.0,
                purchase=2.0,
                sales=0.0,
                closing=0.0,
                pur_val=0.0,
                sale_val=277.93,
                close_val=0.0,
            ),
            _make_item(
                7,
                code="03046",
                name="CLARINA ANT",
                pack="1X60M",
                opening=3.0,
                purchase=0.0,
                sales=1.0,
                closing=2.0,
                pur_val=0.0,
                sale_val=115.94,
                close_val=194.74,
            ),
        ]
        reread_items = [
            _make_item(
                6,
                code="03009",
                name="DIAREX TAB.",
                pack="1X30'S",
                opening=0.0,
                purchase=100.0,
                sales=100.0,
                closing=0.0,
                pur_val=8847.0,
                sale_val=9011.94,
                close_val=0.0,
            ),
            _make_item(
                12,
                code="03080",
                name="CLARINA ANT",
                pack="1X30G",
                opening=2.0,
                purchase=0.0,
                sales=2.0,
                closing=0.0,
                pur_val=0.0,
                sale_val=277.93,
                close_val=0.0,
            ),
            _make_item(
                13,
                code="03046",
                name="CLARINA ANT",
                pack="1X60M",
                opening=3.0,
                purchase=0.0,
                sales=1.0,
                closing=2.0,
                pur_val=0.0,
                sale_val=115.94,
                close_val=194.74,
            ),
        ]
        merged = merge_reread(first_items, reread_items)
        self.assertEqual(merged[0]["opening_qty"], 2.0)
        self.assertEqual(merged[0]["receipts_qty"], 0.0)
        self.assertEqual(merged[0]["sales_qty"], 2.0)
        self.assertEqual(merged[0]["closing_qty"], 0.0)
        self.assertEqual(merged[1]["product_code"], "03046")
        self.assertEqual(merged[1]["opening_qty"], 3.0)
        self.assertEqual(merged[1]["sales_qty"], 1.0)
        self.assertEqual(merged[1]["closing_qty"], 2.0)

        # Also verify pack-only disambiguation when barcode is blank on both passes.
        first_no_code = [
            _make_item(
                6,
                code=None,
                name="CLARINA ANT",
                pack="1X30G",
                opening=0.0,
                purchase=2.0,
                sales=0.0,
                closing=0.0,
                pur_val=0.0,
                sale_val=277.93,
                close_val=0.0,
            ),
            _make_item(
                7,
                code=None,
                name="CLARINA ANT",
                pack="1X60M",
                opening=3.0,
                purchase=0.0,
                sales=1.0,
                closing=2.0,
                pur_val=0.0,
                sale_val=115.94,
                close_val=194.74,
            ),
        ]
        reread_no_code = [dict(x, product_code=None) for x in reread_items[1:]]
        merged_no_code = merge_reread(first_no_code, reread_no_code)
        self.assertEqual(merged_no_code[0]["opening_qty"], 2.0)
        self.assertEqual(merged_no_code[0]["sales_qty"], 2.0)
        self.assertEqual(merged_no_code[1]["sales_qty"], 1.0)

    def test_clears_stray_margin_row_code_and_parses_alpha_period_and_clipped_footer(self):
        items = []
        for idx in range(10):
            items.append(
                _make_item(
                    idx + 1,
                    code=f"0300{idx}",
                    name=f"PRODUCT {idx}",
                    pack="1X60'S",
                    opening=10.0,
                    purchase=50.0,
                    sales=40.0,
                    closing=20.0,
                    pur_val=5000.0,
                    sale_val=4200.0,
                    close_val=2000.0,
                )
            )
        # Margin row 16 leaked into blank Barcode cell on one SKU.
        items.append(
            _make_item(
                11,
                code="16",
                name="DIABECON TA",
                pack="1X60'S",
                opening=20.0,
                purchase=500.0,
                sales=501.0,
                closing=19.0,
                pur_val=62885.25,
                sale_val=63836.88,
                close_val=2339.33,
            )
        )
        # Bottom-clipped Total Value row under-reading every verified line sum.
        clipped_footer = {
            "product_name": "Total Value (in)",
            "sales_value": 105836.01,
            "closing_value": 12339.30,
            "is_total_row": True,
            "extra": {
                "purchase_value": 112885.00,
                "receipts_value": 112885.00,
                "y_center": 1.195,
            },
        }
        stamped = _stamp_vision_result(
            filename="page_1 (2).jpg",
            ext=".jpg",
            line_items=items,
            column_map=BARCODE_COLS,
            classified={"row_status_counts": {"VALID": len(items)}, "valid_ratio": 1.0},
            errors=[],
            gemini_calls=2,
            gemini_budget=2,
            stockist_name="SOUTH DELHI DISTRIBUTORS",
            statement_period="01-Oct-26 TO: 31-Oct-26",
            totals_rows=[clipped_footer],
        )
        self.assertEqual(stamped["period_from"], "2026-10-01")
        self.assertEqual(stamped["period_to"], "2026-10-31")
        self.assertEqual(stamped["report_title"], "Stock And Sales")
        self.assertIsNone(stamped["line_items"][10]["product_code"])

        finalized = apply_stock_reconciliation(stamped, request_id="test-clipped", page=1)
        tot = finalized["totals"]
        ex = tot["extra"]
        self.assertAlmostEqual(tot["opening_qty"], 120.0, places=2)
        self.assertAlmostEqual(tot["receipts_qty"], 1000.0, places=2)
        self.assertAlmostEqual(tot["sales_qty"], 901.0, places=2)
        self.assertAlmostEqual(tot["closing_qty"], 219.0, places=2)
        self.assertAlmostEqual(tot["sales_value"], 105836.88, places=2)
        self.assertAlmostEqual(tot["closing_value"], 22339.33, places=2)
        self.assertAlmostEqual(ex["purchase_value"], 112885.25, places=2)
        self.assertTrue(ex["no_opening_value"])
        self.assertFalse(ex.get("TOTAL_MISMATCH"))
        self.assertIn("clipped_vision_total_row_ignored", ex)
        self.assertTrue(ex["stock_validation"]["is_valid"])
        self.assertTrue(ex["financial_validation"]["is_valid"])
        self.assertTrue(ex["source_reconciliation"]["is_valid"])

    def test_genuine_larger_cumulative_footer_is_not_demoted(self):
        items = [
            _make_item(
                idx + 1,
                code=f"0300{idx}",
                name=f"PRODUCT {idx}",
                pack="1X60'S",
                opening=10.0,
                purchase=50.0,
                sales=40.0,
                closing=20.0,
                pur_val=5000.0,
                sale_val=4200.0,
                close_val=2000.0,
            )
            for idx in range(11)
        ]
        cumulative_footer = {
            "product_name": "Total Value (00)",
            "sales_value": 150000.00,
            "closing_value": 50000.00,
            "is_total_row": True,
            "extra": {
                "purchase_value": 120000.00,
                "receipts_value": 120000.00,
                "y_center": 0.96,
            },
        }
        stamped = _stamp_vision_result(
            filename="partial_page.jpg",
            ext=".jpg",
            line_items=items,
            column_map=BARCODE_COLS,
            classified={"row_status_counts": {"VALID": len(items)}, "valid_ratio": 1.0},
            errors=[],
            gemini_calls=1,
            gemini_budget=2,
            statement_period="01-Oct-26 TO: 31-Oct-26",
            totals_rows=[cumulative_footer],
        )
        ex = stamped["totals"]["extra"]
        self.assertNotIn("clipped_vision_total_row_ignored", ex)
        self.assertAlmostEqual(stamped["totals"]["sales_value"], 150000.00, places=2)
        self.assertTrue(ex.get("TOTAL_MISMATCH"))

    def test_ocr_enrichment_overrides_date_range_pseudo_title(self):
        res = {"report_title": "01-Oct-26 TO: 31-Oct-26", "period_from": None, "period_to": None}
        _enrich_stock_statement_header_from_ocr(res, WPS_UNREAD_HEADER_OCR)
        self.assertEqual(res["report_title"], "Stock And Sales")
        self.assertEqual(res["period_from"], "2026-10-01")
        self.assertEqual(res["period_to"], "2026-10-31")
        self.assertEqual(_clear_stray_margin_row_codes([], BARCODE_COLS), 0)


if __name__ == "__main__":
    unittest.main()

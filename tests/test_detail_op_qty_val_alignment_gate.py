"""Stock and Sales Detail Op.Qty alignment + Excel header aliases (no live Gemini)."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import _xls_norm_header
from services.stock_direct_vision import (
    _detail_op_qty_val_alignment_signals,
    validate_stock_direct_vision,
)
from services.stock_image_vision import assess_stock_structured_quality


def _row(
    name: str,
    *,
    opening: float,
    receipts: float,
    sales: float,
    closing: float,
    opening_value: float = 0.0,
    receipts_value: float = 0.0,
    sales_value: float = 0.0,
    closing_value: float = 0.0,
    sl_no: int | None = None,
) -> dict:
    extra = {}
    if sl_no is not None:
        extra["sl_no"] = sl_no
    if opening_value:
        extra["opening_value"] = opening_value
    if receipts_value:
        extra["receipts_value"] = receipts_value
    return {
        "product_name": name,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
        "opening_value": opening_value or None,
        "receipts_value": receipts_value or None,
        "sales_value": sales_value,
        "closing_value": closing_value,
        "extra": extra,
    }


class DetailOpQtyValAlignmentGateTests(unittest.TestCase):
    def test_excel_detail_headers_map_op_p_s_cl(self):
        self.assertEqual(_xls_norm_header("Op.Qty"), "op")
        self.assertEqual(_xls_norm_header("Op.Val"), "opval")
        self.assertEqual(_xls_norm_header("P.Qty"), "pur")
        self.assertEqual(_xls_norm_header("P.Val"), "purval")
        self.assertEqual(_xls_norm_header("S.Qty"), "sale")
        self.assertEqual(_xls_norm_header("S.Val"), "sval")
        self.assertEqual(_xls_norm_header("Cl.Qty"), "bal")
        self.assertEqual(_xls_norm_header("Cl.Val"), "bval")
        self.assertEqual(_xls_norm_header("P.Sch"), "ignore")
        self.assertEqual(_xls_norm_header("S.Sch"), "ignore")

    def test_op_copied_into_receipts_flags_soft_fail(self):
        # Printed: Op=41, P=0, S=3, Cl=38 — misread copies Op into P.
        rows = [
            _row(
                "ARJUNA TAB.",
                opening=41,
                receipts=41,
                sales=3,
                closing=38,
                opening_value=10152.42,
                receipts_value=10152.42,
                sales_value=742.86,
                closing_value=9409.56,
                sl_no=1,
            ),
            _row(
                "BRESOL SYP.",
                opening=32,
                receipts=32,
                sales=24,
                closing=39,
                opening_value=5191.23,
                receipts_value=5191.23,
                sales_value=3931.2,
                closing_value=6337.83,
                sl_no=5,
            ),
        ] + [
            _row(f"FILLER {i}", opening=10, receipts=10, sales=1, closing=9, sl_no=i)
            for i in range(10, 16)
        ]
        result = {
            "line_items": rows,
            "totals": {
                "sales_value": 101044.53,
                "closing_value": 364776.27,
                "extra": {"layout": "stock_sales_op_qty_val"},
            },
        }
        align = _detail_op_qty_val_alignment_signals(result)
        self.assertGreaterEqual(align["op_into_receipts"], 2)
        self.assertIn("op_copied_into_receipts_majority", align["soft_reasons"])
        validation = validate_stock_direct_vision(
            result, layout="stock_sales_op_qty_val"
        )
        self.assertTrue(validation.get("ok"), validation)
        self.assertFalse(validation.get("soft_ok"), validation)
        self.assertIn("op_copied_into_receipts_majority", validation.get("soft_reasons") or [])

    def test_excel_aligned_skips_alignment_gate(self):
        rows = [
            _row(
                "ARJUNA TAB.",
                opening=41,
                receipts=41,
                sales=3,
                closing=38,
                opening_value=10152.42,
                receipts_value=10152.42,
                sl_no=1,
            )
            for _ in range(6)
        ]
        result = {
            "line_items": rows,
            "totals": {
                "sales_value": 100.0,
                "closing_value": 100.0,
                "extra": {
                    "layout": "stock_sales_op_qty_val",
                    "extraction_method": "docx_stock_sales_detail",
                    "excel_column_aligned": True,
                },
            },
        }
        align = _detail_op_qty_val_alignment_signals(result)
        self.assertTrue(align.get("skipped_excel_aligned"))
        self.assertEqual(align.get("soft_reasons"), [])
        decision = assess_stock_structured_quality(result)
        self.assertNotIn("op_copied_into_receipts_majority", decision.get("reasons") or [])

    def test_sl_no_row_count_mismatch(self):
        rows = [
            _row(f"SKU {i}", opening=1, receipts=0, sales=0, closing=1, sl_no=i)
            for i in (1, 2, 3, 4, 5, 45)
        ]
        result = {
            "line_items": rows,
            "totals": {
                "sales_value": 101044.53,
                "closing_value": 364776.27,
                "extra": {"layout": "stock_sales_op_qty_val"},
            },
        }
        align = _detail_op_qty_val_alignment_signals(result)
        self.assertEqual(align["max_sl_no"], 45)
        self.assertTrue(align["sl_no_mismatch"])
        self.assertIn("sl_no_row_count_mismatch", align["soft_reasons"])

    def test_seller_enrich_does_not_truncate_harsh(self):
        from services.sales_statement_extractor import (
            _enrich_stock_statement_header_from_ocr,
            empty_result,
        )

        result = empty_result("detail.jpg", "jpg")
        result["stockist_name"] = "HAR"
        _enrich_stock_statement_header_from_ocr(
            result,
            "Stock and Sales Detail Report\n"
            "Seller : HARSH DRUG DISTRIBUTORS\n"
            "From 01-OCT-2026 to 31-OCT-2026\n",
        )
        self.assertIn("HARSH", str(result.get("stockist_name") or "").upper())
        self.assertIn("DRUG", str(result.get("stockist_name") or "").upper())

    def test_header_total_mismatch_with_op_copy(self):
        rows = [
            _row(
                "ARJUNA TAB.",
                opening=41,
                receipts=41,
                sales=3,
                closing=38,
                opening_value=10152.42,
                receipts_value=10152.42,
                sales_value=742.86,
                closing_value=9409.56,
                sl_no=1,
            )
        ] + [
            _row(
                f"FILLER {i}",
                opening=10,
                receipts=10,
                sales=1,
                closing=9,
                sales_value=100.0,
                closing_value=500.0,
                sl_no=i,
            )
            for i in range(2, 12)
        ]
        result = {
            "line_items": rows,
            "totals": {
                # Printed Detail Total / last GRAND TOTAL (far above line sums).
                "sales_value": 101044.53,
                "closing_value": 364776.27,
                "extra": {"layout": "stock_sales_op_qty_val"},
            },
        }
        align = _detail_op_qty_val_alignment_signals(result)
        self.assertIn("op_copied_into_receipts_majority", align["soft_reasons"])
        self.assertIn("header_total_mismatch", align["soft_reasons"])
        decision = assess_stock_structured_quality(result)
        self.assertTrue(decision.get("needs_direct_gemini"), decision)
        self.assertIn("op_copied_into_receipts_majority", decision.get("reasons") or [])


if __name__ == "__main__":
    unittest.main()

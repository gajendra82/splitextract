"""OP / Receipts / Sales / Closing two-line wrap (Sale Val under product name)."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _looks_like_op_receipts_sales_closing_arrow_text,
    _looks_like_pack_op_pur_bal_stock_sale_text,
    _op_stk_needs_wrap_sales_reread,
    _parse_op_receipts_sales_closing_wrap_lines,
    _pharmassist_divert_acceptable,
    _result_looks_like_op_receipts_wrap_sales_miss,
    _op_receipts_wrap_vision_acceptable,
    empty_result,
)


WRAP_FIXTURE = """
Product Name                 Packing      OP   <---Receipts--->  <----
                                              Sales---->  <---Closing---->
                                 Qty      Qty      Value      Qty      Value      Qty      Value
-----------------------------------------------------------------------------------------------
***HIMALYA OTX***
ASHWAGANDHA TABLETS          60'S         60        0       0.00       36
6354.36        24      4236.24
GASEX SYP ELAICHI FLAVOUR    200ML         0       56    5673.36       56
5673.36         0         0.00
GASEX TABS                   100'S        31     6600  903312.0     6606
904043.3       25      3047.25
KOFLET SYR                   100ML        51      280  21019.60      315
23591.75       16      1175.84
""".strip()


class OpReceiptsSalesClosingWrapTests(unittest.TestCase):
    def test_arrow_header_detector(self):
        self.assertTrue(
            _looks_like_op_receipts_sales_closing_arrow_text(WRAP_FIXTURE)
        )
        # Must not steal the abbreviated Op/Pur/Bal Val path.
        self.assertFalse(_looks_like_pack_op_pur_bal_stock_sale_text(WRAP_FIXTURE))
        self.assertFalse(
            _looks_like_op_receipts_sales_closing_arrow_text(
                "Item Name pack Op Pur Sale Bal"
            )
        )

    def test_wrap_line_merge_maps_sales_and_closing(self):
        items = _parse_op_receipts_sales_closing_wrap_lines(WRAP_FIXTURE)
        self.assertGreaterEqual(len(items), 4)
        ash = next(i for i in items if i["product_name"].startswith("ASHWAGANDHA"))
        self.assertEqual(ash["opening_qty"], 60.0)
        self.assertEqual(ash["receipts_qty"], 0.0)
        self.assertEqual(ash["sales_qty"], 36.0)
        self.assertEqual(ash["sales_value"], 6354.36)
        self.assertEqual(ash["closing_qty"], 24.0)
        self.assertEqual(ash["closing_value"], 4236.24)
        self.assertEqual(ash["extra"]["purchase_value"], 0.0)

        gasex = next(i for i in items if i["product_name"] == "GASEX TABS")
        self.assertEqual(gasex["opening_qty"], 31.0)
        self.assertEqual(gasex["receipts_qty"], 6600.0)
        self.assertEqual(gasex["extra"]["purchase_value"], 903312.0)
        self.assertEqual(gasex["sales_qty"], 6606.0)
        self.assertEqual(gasex["sales_value"], 904043.3)
        self.assertEqual(gasex["closing_qty"], 25.0)
        self.assertEqual(gasex["closing_value"], 3047.25)

        # Identity: opening + receipts - sales == closing (printed, not rewritten).
        for row in items:
            opening = float(row["opening_qty"])
            receipts = float(row["receipts_qty"])
            sales = float(row["sales_qty"])
            closing = float(row["closing_qty"])
            self.assertAlmostEqual(opening + receipts - sales, closing, places=2)

    def test_pharmassist_divert_rejects_wrap_spill_without_chrome(self):
        result = empty_result("143.jpg", "jpg")
        result["report_title"] = "Stock and Sale Report"
        result["line_items"] = [
            {
                "product_name": f"ITEM {i}",
                "opening_qty": 30.0,
                "receipts_qty": 0.0,
                "sales_qty": 5.0,
                "sales_value": 0.0,
                "closing_qty": 4000.0 + i,
                "closing_value": 0.0,
            }
            for i in range(8)
        ]
        result["totals"]["extra"]["stock_vision_locked"] = True
        self.assertFalse(
            _pharmassist_divert_acceptable(result, require_native_chrome=True)
        )
        self.assertFalse(
            _pharmassist_divert_acceptable(result, require_native_chrome=False)
        )

    def test_wrap_sales_reread_trigger(self):
        result = empty_result("143.jpg", "jpg")
        result["line_items"] = [
            {
                "product_name": f"ITEM {i}",
                "opening_qty": 60.0,
                "receipts_qty": 0.0,
                "sales_qty": 36.0,
                "sales_value": None,
                "closing_qty": 24.0,
                "closing_value": 4000.0 + i,
            }
            for i in range(8)
        ]
        self.assertTrue(_op_stk_needs_wrap_sales_reread(result))
        result["line_items"][0]["sales_value"] = 100.0
        result["line_items"][1]["sales_value"] = 200.0
        result["line_items"][2]["sales_value"] = 300.0
        self.assertFalse(_op_stk_needs_wrap_sales_reread(result))

    def test_txt_stock_fallback_uses_wrap_merge(self):
        from services.sales_statement_extractor import _parse_text_stock_fallback

        out = _parse_text_stock_fallback(WRAP_FIXTURE, "wrap.txt")
        self.assertIsNotNone(out)
        self.assertEqual(
            out["totals"]["extra"]["extraction_method"],
            "op_receipts_sales_closing_wrap",
        )
        ash = next(
            i for i in out["line_items"] if i["product_name"].startswith("ASHWAGANDHA")
        )
        self.assertEqual(ash["sales_qty"], 36.0)
        self.assertEqual(ash["sales_value"], 6354.36)
        self.assertEqual(ash["closing_qty"], 24.0)

    def test_wrap_sales_miss_detector_from_pharmassist_spill(self):
        # Live miss: Sale Qty parked in closing_qty, sales_* zeroed.
        result = empty_result("143.jpg", "jpg")
        result["line_items"] = [
            {
                "product_name": "ASHWAGANDHA TABLETS",
                "opening_qty": 60.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 36.0,
                "closing_value": 0.0,
            },
            {
                "product_name": "GASEX SYP",
                "opening_qty": 0.0,
                "receipts_qty": 56.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 56.0,
                "closing_value": 0.0,
            },
            {
                "product_name": "GASEX TABS",
                "opening_qty": 31.0,
                "receipts_qty": 6600.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 6606.0,
                "closing_value": 903312.0,
            },
            {
                "product_name": "GOKSHURA",
                "opening_qty": 36.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 3.0,
                "closing_value": 0.0,
            },
            {
                "product_name": "HIMCOCID",
                "opening_qty": 28.0,
                "receipts_qty": 28.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 41.0,
                "closing_value": 2605.12,
            },
        ]
        self.assertTrue(_result_looks_like_op_receipts_wrap_sales_miss(result))

    def test_wrap_vision_acceptable_requires_sales_qty_and_value(self):
        result = empty_result("143.jpg", "jpg")
        result["line_items"] = [
            {
                "product_name": f"ITEM {i}",
                "opening_qty": 60.0,
                "receipts_qty": 0.0,
                "sales_qty": 36.0,
                "sales_value": 6354.36,
                "closing_qty": 24.0,
                "closing_value": 4236.24,
            }
            for i in range(6)
        ]
        self.assertTrue(_op_receipts_wrap_vision_acceptable(result))
        for row in result["line_items"]:
            row["sales_qty"] = 0.0
            row["sales_value"] = 0.0
            row["closing_qty"] = 36.0
        self.assertFalse(_op_receipts_wrap_vision_acceptable(result))

    def test_locked_wrap_skips_stock_image_gemini_overwrite(self):
        """Regression: one COLUMN_ASSIGNMENT must not wipe Sale Val via gemini."""
        from services.stock_direct_vision import is_stock_vision_locked
        from services.stock_image_vision import apply_direct_stock_image_gemini

        result = empty_result("143.jpg", "jpg")
        result["line_items"] = [
            {
                "product_name": f"ITEM {i}",
                "opening_qty": 60.0,
                "receipts_qty": 0.0,
                "sales_qty": 36.0,
                "sales_value": 6354.36,
                "closing_qty": 24.0,
                "closing_value": 4236.24,
            }
            for i in range(6)
        ]
        extra = result.setdefault("totals", {}).setdefault("extra", {})
        extra["extraction_method"] = "op_receipts_sales_closing_wrap_vision"
        extra["layout"] = "op_receipts_sales_closing"
        extra["stock_vision_locked"] = True
        extra["stock_image_vision_decided"] = True
        self.assertTrue(is_stock_vision_locked(result))
        out = apply_direct_stock_image_gemini(result, b"", "143.jpg", ".jpg")
        self.assertEqual(
            out["totals"]["extra"]["extraction_method"],
            "op_receipts_sales_closing_wrap_vision",
        )
        self.assertEqual(out["line_items"][0]["sales_value"], 6354.36)


if __name__ == "__main__":
    unittest.main()

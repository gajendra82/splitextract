"""Empty-OCR LstSL|Open|Recd must run before Op_Stk on phone photos.

Op_Stk before SSA shifts Recd on these sheets (e.g. GERIFORTE Recd 168→28).
"""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from PIL import Image

from services.sales_statement_extractor import (
    _lstsl_result_looks_like_sale_sval_wipe,
    _op_stk_lms1_identity_fail_rate,
    _text_looks_like_lstsl_open_recd_chrome,
)


class LstslAfterSsaUnusableEmptyOcrTests(unittest.TestCase):
    def test_chrome_detects_lstsl_open_recd_sales_close(self):
        text = (
            "BACHHAN MEDICAL AGENCIES\nStock & Sales Report\n"
            "Product Name Pack LstSL Open Recd. Sales Close Order Pend LstMove"
        )
        self.assertTrue(_text_looks_like_lstsl_open_recd_chrome(text))

    def test_lstsl_qty_grid_not_sale_sval_wipe(self):
        """Footer-only Sales Value: line sales_value=0 is normal, not a wipe."""
        items = []
        for i in range(10):
            items.append(
                {
                    "product_name": f"SKU {i}",
                    "packing": "60TAB",
                    "opening_qty": 10.0 + i,
                    "receipts_qty": 5.0,
                    "sales_qty": 3.0 + (i % 3),
                    "closing_qty": 12.0 + i,
                    "sales_value": 0.0,
                    "extra": {"flags": []},
                }
            )
        result = {"line_items": items, "report_title": "Stock & Sales Report"}
        self.assertFalse(_lstsl_result_looks_like_sale_sval_wipe(result))

    def test_lstsl_method_footer_not_sale_sval_wipe(self):
        items = [
            {
                "product_name": f"SKU {i}",
                "packing": "60TAB",
                "opening_qty": 10.0,
                "receipts_qty": 0.0,
                "sales_qty": 3.0 + i,
                "closing_qty": 7.0,
                "sales_value": 0.0,
                "extra": {},
            }
            for i in range(10)
        ]
        result = {
            "line_items": items,
            "totals": {
                "extra": {
                    "extraction_method": "lstsl_open_recd_vision",
                    "layout": "lstsl_open_recd_sales",
                    "total_row_source": "lstsl_open_recd_footer",
                }
            },
        }
        self.assertFalse(_lstsl_result_looks_like_sale_sval_wipe(result))

    def test_geriforte_style_identity_ok_on_lstsl(self):
        items = [
            {
                "product_name": "GERIFORTE SYRUP",
                "packing": "200",
                "opening_qty": 28.0,
                "receipts_qty": 168.0,
                "sales_qty": 112.0,
                "closing_qty": 84.0,
                "sales_value": 0.0,
                "extra": {},
            },
            {
                "product_name": "BONNISAN DROP",
                "packing": "30 ML",
                "opening_qty": 53.0,
                "receipts_qty": 0.0,
                "sales_qty": 11.0,
                "closing_qty": 42.0,
                "sales_value": 0.0,
                "extra": {},
            },
            {
                "product_name": "CYSTONE SYP",
                "packing": "200 ML",
                "opening_qty": 9.0,
                "receipts_qty": 28.0,
                "sales_qty": 37.0,
                "closing_qty": 0.0,
                "sales_value": 0.0,
                "extra": {},
            },
            {
                "product_name": "PLATENZA TAB",
                "packing": "1*20",
                "opening_qty": 98.0,
                "receipts_qty": 0.0,
                "sales_qty": 60.0,
                "closing_qty": 38.0,
                "sales_value": 0.0,
                "extra": {},
            },
            {
                "product_name": "LIV 52 DS TAB",
                "packing": "60*1",
                "opening_qty": 3.0,
                "receipts_qty": 100.0,
                "sales_qty": 49.0,
                "closing_qty": 54.0,
                "sales_value": 0.0,
                "extra": {},
            },
        ]
        # Pad to satisfy helpers that expect denser sheets.
        while len(items) < 8:
            items.append(dict(items[0]))
        fail = _op_stk_lms1_identity_fail_rate({"line_items": items})
        self.assertLessEqual(fail, 0.20)

    def test_empty_ocr_lstsl_wins_after_ssa_unusable(self):
        """Empty OCR + SSA miss must keep LstSL (not sale_sval_wipe reject)."""
        from services import sales_statement_extractor as sse

        img = Image.new("RGB", (1200, 1600), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()

        lstsl_result = {
            "source_file": "1242349947263683.jpg",
            "source_format": "jpg",
            "report_title": "Stock & Sales Report",
            "line_items": [
                {
                    "product_name": "GERIFORTE SYRUP",
                    "packing": "200",
                    "opening_qty": 28.0,
                    "receipts_qty": 168.0,
                    "sales_qty": 112.0,
                    "closing_qty": 84.0,
                    "sales_value": 0.0,
                    "extra": {},
                },
                {
                    "product_name": "BONNISAN DROP",
                    "packing": "30 ML",
                    "opening_qty": 53.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 11.0,
                    "closing_qty": 42.0,
                    "sales_value": 0.0,
                    "extra": {},
                },
            ],
            "totals": {
                "opening_value": 173350.29,
                "sales_value": 101570.11,
                "closing_value": 170835.94,
                "extra": {
                    "extraction_method": "lstsl_open_recd_vision",
                    "layout": "lstsl_open_recd_sales",
                    "total_row_source": "lstsl_open_recd_footer",
                    "last_month_sales_value": 107782.26,
                },
            },
        }
        while len(lstsl_result["line_items"]) < 8:
            lstsl_result["line_items"].append(dict(lstsl_result["line_items"][0]))

        op_stk_calls = []

        def _no_op_stk(*_a, **_k):
            op_stk_calls.append(1)
            return None

        with patch.object(sse, "_ocr_image_to_text", return_value=""), patch.object(
            sse, "_lstsl_vision_when_ocr_empty_enabled", return_value=True
        ), patch.object(
            sse, "_ssa_before_lstsl_empty_ocr_enabled", return_value=True
        ), patch.object(
            sse, "_extract_ssa_opening_receipt_issue_dump_image", return_value=None
        ), patch.object(
            sse, "_extract_lstsl_open_recd_vision", return_value=lstsl_result
        ), patch.object(
            sse, "_extract_op_stk_rcpts_stock_sale_vision", side_effect=_no_op_stk
        ), patch.object(
            sse, "_op_stk_lms1_identity_fail_rate", return_value=0.1
        ):
            result = sse._parse_image(data, "1242349947263683.jpg", ".jpg")

        self.assertEqual(op_stk_calls, [])
        items = result.get("line_items") or []
        self.assertGreaterEqual(len(items), 2)
        self.assertEqual(items[0]["product_name"], "GERIFORTE SYRUP")
        self.assertEqual(items[0]["receipts_qty"], 168.0)
        self.assertEqual(items[0]["sales_qty"], 112.0)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(
            extra.get("early_vision_reason"), "lstsl_after_ssa_unusable_empty_ocr"
        )
        self.assertEqual(extra.get("extraction_method"), "lstsl_open_recd_vision")
        # Footer-only Sales Value is correct for LstSL|Open|Recd.
        self.assertEqual(extra.get("total_row_source"), "lstsl_open_recd_footer")
        self.assertAlmostEqual(result["totals"]["sales_value"], 101570.11, places=2)


if __name__ == "__main__":
    unittest.main()

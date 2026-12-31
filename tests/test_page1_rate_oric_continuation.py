"""Regression tests for headerless Rate + 4-pair ORIC continuation photo (page_1.jpg)."""

from __future__ import annotations

import unittest

from services.stock_vision_table import (
    _footer_is_valid_cumulative_continuation,
    map_vision_table,
)


def _page1_like_tables():
    """Shape of page_1.jpg: Rate before 4 Qty/Value pairs + 2 dashed TOTAL tables."""
    rows = [
        ["HIORA K MOUTH WASH", "150 ML", "84.15", "21", "1767.15", "25", "2103.75", "9", "854.28", "37", "3113.55", "12", "2/28"],
        ["HIORA K TOOTH PASTE", "100 GM", "108.06", "26", "2809.56", "50", "5403.00", "16", "1950.40", "60", "6483.60", "10", "1/29"],
        ["HIORA K TOOTH PASTE", "50 GM", "71.59", "3", "214.77", "50", "3579.50", "3", "242.28", "50", "3579.50", "2", "5/27"],
        ["HIORA PAIN GEL", "10 GM", "33.52", None, "0.00", None, "0.00", None, "0.00", None, "0.00", None, None],
        ["HIORA SG GEL", "10 GM", "75.65", "24", "1815.60", None, "0.00", "10", "853.40", "14", "1059.10", "14", "5/28"],
        ["HIORA TOOTHPASTE", "100 GM", "72.31", None, "0.00", None, "0.00", None, "0.00", None, "0.00", None, None],
        ["LIV 52 DROP", "60 ML", "97.94", "8", "783.52", "100", "9794.00", "61", "6739.28", "47", "4603.18", None, "6/29"],
        ["MENTAT SYP", "200 ML", "173.58", "22", "3818.76", None, "0.00", "14", "2741.20", "8", "1388.64", "8", "11/27"],
        ["MENTAT TAB", "60 NOS", "139.14", "102", "14192.28", None, "0.00", "6", "941.76", "96", "13357.44", "96", "1/27"],
        ["PUNARNAVA TABLET", "60 NOS", "130.01", None, "0.00", None, "0.00", None, "0.00", None, "0.00", None, None],
        ["QUISTA KIDZ VANILLA", "200 GM", "205.7", None, "0.00", None, "0.00", None, "0.00", None, "0.00", None, None],
        ["SEPTILIN SYP", "200 ML", "151.96", "27", "4102.92", None, "0.00", "16", "2742.72", "11", "1671.56", "11", "12/28"],
        ["SEPTILIN TAB", "60 NOS", "173.58", "73", "12671.34", None, "0.00", "11", "2153.80", "62", "10761.96", "62", "3/29"],
    ]
    return {
        "tables": [
            {
                "table_index": 0,
                "column_count": 13,
                "header_rows": [
                    [{"col_index": i, "text": str(v or "")} for i, v in enumerate(rows[0])]
                ],
                "rows": [
                    {"row_index": i, "is_total_row": False, "cells": list(r)}
                    for i, r in enumerate(rows)
                ]
                + [
                    {
                        "row_index": 13,
                        "is_total_row": True,
                        "cells": ["TOTAL", None, None, "804", "96532.02", "225", "20880.25", "358", "43832.43", "671", "78555.09", "0", None],
                    }
                ],
            },
            {
                "table_index": 1,
                "column_count": 13,
                "header_rows": [
                    [
                        {"col_index": i, "text": str(v or "")}
                        for i, v in enumerate(["TOTAL", None, None, "1718", "256967.53", "595", "92523.15", "940", "169607.55", "1373", "199133.43", "0", None])
                    ]
                ],
                "rows": [
                    {
                        "row_index": 0,
                        "is_total_row": True,
                        "cells": ["TOTAL", None, None, "1718", "256967.53", "595", "92523.15", "940", "169607.55", "1373", "199133.43", "0", None],
                    }
                ],
                "proposed_mapping": [
                    {"col_index": 3, "field": "opening_qty", "confidence": 0.9},
                    {"col_index": 4, "field": "opening_value", "confidence": 0.9},
                    {"col_index": 5, "field": "purchase_qty", "confidence": 0.9},
                    {"col_index": 6, "field": "purchase_value", "confidence": 0.9},
                    {"col_index": 7, "field": "sales_qty", "confidence": 0.9},
                    {"col_index": 8, "field": "sales_value", "confidence": 0.9},
                ],
            },
        ]
    }


class Page1RateOricContinuationTests(unittest.TestCase):
    def test_peels_leading_rate_and_carries_map_to_cumulative_total_table(self):
        mapped = map_vision_table(_page1_like_tables(), request_id="page1-test")
        canons = [c["canonical"] for c in mapped["column_map"]]
        self.assertEqual(
            canons[:11],
            [
                "product_name",
                "pack",
                "rate",
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )
        items = mapped["line_items"]
        self.assertEqual(len(items), 13)
        by = {(i["product_name"], i["packing"]): i for i in items}
        hw = by[("HIORA K MOUTH WASH", "150 ML")]
        self.assertEqual(hw["opening_qty"], 21.0)
        self.assertEqual(hw["opening_value"], 1767.15)
        self.assertEqual(hw["receipts_qty"], 25.0)
        self.assertEqual(hw["sales_qty"], 9.0)
        self.assertEqual(hw["sales_value"], 854.28)
        self.assertEqual(hw["closing_qty"], 37.0)
        self.assertEqual(hw["closing_value"], 3113.55)
        # All 13 visible rows satisfy op + rc - sl == cl.
        for it in items:
            op = float(it.get("opening_qty") or 0.0)
            rc = float(it.get("receipts_qty") or 0.0)
            sl = float(it.get("sales_qty") or 0.0)
            cl = float(it.get("closing_qty") or 0.0)
            self.assertAlmostEqual(op + rc - sl, cl, places=2)

        tots = mapped["totals_rows"]
        self.assertEqual(len(tots), 2)
        self.assertEqual(tots[-1]["opening_qty"], 1718.0)
        self.assertEqual(tots[-1]["receipts_qty"], 595.0)
        self.assertEqual(tots[-1]["sales_qty"], 940.0)
        self.assertEqual(tots[-1]["sales_value"], 169607.55)
        self.assertEqual(tots[-1]["closing_qty"], 1373.0)
        self.assertEqual(tots[-1]["closing_value"], 199133.43)

    def test_cumulative_continuation_footer_helper(self):
        from services.stock_row_classifier import classify_result
        from services.stock_vision_table import _stamp_vision_result

        mapped = map_vision_table(_page1_like_tables(), request_id="page1-stamp")
        stamped = _stamp_vision_result(
            filename="page_1.jpg",
            ext=".jpg",
            line_items=mapped["line_items"],
            column_map=mapped["column_map"],
            classified=classify_result({"line_items": mapped["line_items"]}),
            errors=mapped["errors"],
            gemini_calls=1,
            gemini_budget=2,
            totals_rows=mapped["totals_rows"],
        )
        self.assertTrue(_footer_is_valid_cumulative_continuation(stamped))
        extra = stamped["totals"]["extra"]
        self.assertTrue(extra.get("footer_cumulative_partial_page"))
        self.assertTrue(extra.get("stock_image_vision_decided"))
        self.assertFalse(extra.get("vision_footer_mismatch"))
        self.assertEqual(stamped["totals"]["sales_value"], 169607.55)
        self.assertEqual(stamped["totals"]["closing_value"], 199133.43)
        self.assertEqual(stamped["totals"]["sales_qty"], 940.0)
        self.assertEqual(stamped["totals"]["closing_qty"], 1373.0)

    def test_extract_4pair_footer_ocr_recovers_dropped_receipts_and_sales(self):
        from services.stock_vision_table import _extract_4pair_qty_from_footer_ocr_text

        ocr = (
            "SEPTILIN TAB 60 Nos 173.58 73 12671.34 - 0.00 11 2153.80 62 10761.96 62 3/29\n"
            "TOTAL 804 96532.02 225 20880.25 358 43832.43 671 78555.09 0\n"
            "TOTAL 1718 256967.53 595 92523.15 940 169607.55 1373 199133.43 )\n"
        )
        matched = _extract_4pair_qty_from_footer_ocr_text(
            ocr,
            ov=256967.53,
            rv=92523.15,
            sv=169607.55,
            cv=199133.43,
            cur_id_err=250.0,
            cur_fr=0.0,
            cur_fs=595.0,
        )
        self.assertEqual(matched, (1718.0, 595.0, 940.0, 1373.0))

        # Rejects OCR line whose quantities violate opening + receipts - sales == closing.
        bad_ocr = "TOTAL 1718 256967.53 500 92523.15 940 169607.55 1373 199133.43\n"
        self.assertIsNone(
            _extract_4pair_qty_from_footer_ocr_text(
                bad_ocr,
                ov=256967.53,
                rv=92523.15,
                sv=169607.55,
                cv=199133.43,
                cur_id_err=250.0,
                cur_fr=0.0,
                cur_fs=595.0,
            )
        )

    def test_short_page_crop_and_reconciliation_keep_cumulative_partial(self):
        import io
        from PIL import Image, ImageDraw
        from services.stock_reconciliation import apply_stock_reconciliation
        from services.stock_row_classifier import classify_result
        from services.stock_vision_table import (
            _crop_header_plus_footer_band,
            _stamp_vision_result,
        )

        # Render header/body/footer inside top 40% of a blank white photo.
        im = Image.new("RGB", (1354, 906), "white")
        draw = ImageDraw.Draw(im)
        draw.rectangle([50, 260, 1200, 340], fill=(20, 20, 20))
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        cropped = _crop_header_plus_footer_band(
            buf.getvalue(),
            [{"extra": {"y_center": 0.22}}],
        )
        with Image.open(io.BytesIO(cropped)) as out_im:
            self.assertGreater(out_im.width, 0)
            # Must retain dark pixels from the y=260..340 TOTAL band (would be white if cropped at 0.55*906=498).
            extrema = out_im.convert("L").getextrema()
            self.assertLess(extrema[0], 100)

        mapped = map_vision_table(_page1_like_tables(), request_id="page1-recon")
        stamped = _stamp_vision_result(
            filename="page_1.jpg",
            ext=".jpg",
            line_items=mapped["line_items"],
            column_map=mapped["column_map"],
            classified=classify_result({"line_items": mapped["line_items"]}),
            errors=mapped["errors"],
            gemini_calls=1,
            gemini_budget=2,
            totals_rows=mapped["totals_rows"],
        )
        after = apply_stock_reconciliation(stamped, request_id="page1-recon")
        ex = after["totals"]["extra"]
        self.assertTrue(ex.get("footer_cumulative_partial_page"))
        self.assertTrue(ex.get("stock_image_vision_decided"))
        self.assertFalse(ex.get("vision_footer_mismatch"))


if __name__ == "__main__":
    unittest.main()

"""Bottom-band Vision pass recovers printed TOTAL sales_value when truncated."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from PIL import Image

from services.stock_vision_table import (
    _crop_image_bottom_band,
    _vision_footer_total_pass_enabled,
    _vision_totals_have_sales_money,
    build_footer_total_prompt,
)


class TestVisionFooterTotalPass(unittest.TestCase):
    def test_enabled_by_default(self):
        self.assertTrue(_vision_footer_total_pass_enabled())

    def test_totals_have_sales_money(self):
        self.assertFalse(_vision_totals_have_sales_money([]))
        self.assertFalse(
            _vision_totals_have_sales_money(
                [{"product_name": "--Total-->>", "sales_value": 21.0}]
            )
        )
        self.assertTrue(
            _vision_totals_have_sales_money(
                [{"product_name": "--Total-->>", "sales_value": 323842.5}]
            )
        )

    def test_crop_bottom_band_shrinks_height(self):
        img = Image.new("RGB", (400, 1000), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        raw = buf.getvalue()
        cropped = _crop_image_bottom_band(raw, top_ratio=0.70)
        with Image.open(io.BytesIO(cropped)) as out:
            self.assertEqual(out.size[0], 400)
            self.assertLess(out.size[1], 1000)
            self.assertGreater(out.size[1], 200)

    def test_footer_prompt_asks_only_for_total(self):
        text = build_footer_total_prompt("PRODUCT | OPENING | ISSUE")
        self.assertIn("ONLY", text.upper())
        self.assertIn("TOTAL", text.upper())
        self.assertIn("PRODUCT | OPENING | ISSUE", text)


if __name__ == "__main__":
    unittest.main()
